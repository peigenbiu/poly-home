# poly_local_login 1.0.9 —— 修新风「能开不能关」

版本：`manifest.json` = `1.0.9`，`const.py` 的 `VERSION` = `1.0.9_login`
目录：`poly_local_login`（目录名与 domain 一致）

---

## 一句话

1.0.8 里新风有两个会导致实际不可用的问题，1.0.9 修掉：**在 HA 里点开关会直接报错**，以及**开关显示开两秒后又跳回关（设备其实没关）**。

---

## 问题一：点新风开关，HA 直接报错

现象——在 HA 里对新风执行「开启」，日志里出现：

```
无法执行动作 fan/turn_on。
PolyFan.async_turn_on() takes from 1 to 2 positional arguments but 3 were given
```

### 根因

HA 的 `FanEntity` 内部是**位置传参**调用子类的：

```python
# homeassistant/components/fan/__init__.py
await self.async_turn_on(percentage, preset_mode, **kwargs)
```

而 1.0.8 的签名只有一个位置参数：

```python
async def async_turn_on(self, preset_mode: str | None = None, **kwargs):
```

三个位置参数（self + 2 个）塞进只收一个的形参，Python 直接抛 `TypeError`，指令根本发不到网关。

### 1.0.9 的改法

```python
async def async_turn_on(
    self,
    percentage: int | None = None,
    preset_mode: str | None = None,
    **kwargs: Any,
) -> None:
```

两个参数都显式声明，位置传参能对上。`percentage` 不参与业务（这台新风机只有低/中/高三档，没有百分比），只为吃下 HA 传进来的第一个位置参数。

---

## 问题二：显示「开」，两秒后自己跳回「关」

现象——在 HA 或巴法云里开新风，卡片显示开启；约 2 秒后卡片变回关闭，但**新风实际还在转**。再点一次「开」，设备那边收到的是「开」，卡片又跳回关。

### 根因

网关对某类新风机的 `powerSwitch` **回读不可靠**。实测日志：

```
回读 N 属性: {'autoManualMode': 'manual', 'filterStatus': 'normal',
             'powerSwitch': 'off', 'windSpeed': 'high', ...}
```

设备在高速运转，网关回的 `powerSwitch` 仍是 `off`。

而 1.0.8 的回读是**整块替换**属性字典，于是：

```
下发开机 → 乐观更新，UI 显示"开"
        → 6 秒后确认回读（CONFIRM_DELAY_SECONDS = 6）
        → 网关回 powerSwitch=off
        → 整块替换，把"开"冲成"关"
        → 卡片跳回关，设备照转
```

### 1.0.9 的改法（两处配合）

**一、`coordinator.py`：回读不再整块替换，而是和上一次已知属性合并**

```python
previous = self.data or {}
...
prev_props = (previous.get(device_id) or {}).get("properties") or {}
merged["properties"] = {**prev_props, **merged["properties"]}
_LOGGER.debug("回读 %s 属性: %s", device_id, merged["properties"])
```

网关这次没带回的字段，保留上一次的值，不会被"没提到"当成"变回 off"。

**二、`fan.py`：给自己下发的开关指令留一份记忆**

```python
self._assumed_on: bool | None = None

@property
def is_on(self) -> bool:
    if self._props.get("powerSwitch") == "on":
        self._assumed_on = True
        return True
    if self._assumed_on is not None:
        return self._assumed_on
    return False
```

网关明确回 `on` 时以网关为准；网关回 `off`（不可信）时，用本地记住的状态兜底。
`async_turn_on` / `async_set_preset_mode` 置 `True`，`async_turn_off` 置 `False`。

---

## 改了什么（对照表）

| 文件 | 改动 | 解决的问题 |
|---|---|---|
| `fan.py` | `async_turn_on` 签名补 `percentage` 位置参数 | 点开关报 TypeError |
| `fan.py` | 新增 `_assumed_on` 乐观状态，`is_on` 用它兜底 | 卡片跳回"关" |
| `coordinator.py` | 回读属性与上次已知值合并 | 回读把开机状态冲掉 |
| `coordinator.py` | 新增 `回读 N 属性:` 调试日志 | 便于定位网关漏报哪些字段 |
| `manifest.json` | `version` → `1.0.9` | — |
| `const.py` | `VERSION` → `1.0.9_login` | 启动日志显示版本 |

**没有改**的部分：登录流程（`config_flow.py` / `cloud_login.py` / `discovery.py`）、网关协议（`gateway.py` / `protocol.py` / `mqtt.py`）、云端推送（`cloud.py`）全部保持 1.0.8 原样。

---

## 网关地址：不用填 IP，让向导自己扫

`const.py` 里 `DEFAULT_HOST = ""`，代码里没有写死任何人的地址。第一屏只填手机号，**网关地址那一栏留空**就行：

```
① 手机号            → 发短信验证码
② 验证码            → 自动取得 token / user_unique / si / 网关序列号 host_sn
③ 自动扫描局域网     → 本机网段 + HA 配置的内外网网段，并发探测 24313 端口
④ 扫到网关          → 逐个试登录 → 读设备清单 → 完成
   扫不到           → 跳「填写网关地址」，手填一次，其余凭据仍然自动
```

也就是说：**IP 由登录界面的扫描自动填，扫不到才需要手工补一个**。路由器后台查到的网关局域网 IP 填进去即可，端口默认 24313。

---

## 装

1. 把 `poly_local_login` 文件夹整个覆盖到 HA 的 `config/custom_components/poly_local_login/`
2. 删掉 `__pycache__`（可选，保险）：

```bash
docker exec homeassistant sh -c "find /config/custom_components/poly_local_login -name __pycache__ -type d -exec rm -rf {} +"
```

3. 重启 HA 核心：

```bash
docker restart homeassistant
```

4. 看日志确认版本：

```
保利智家 1.0.9_login 启动，AES 后端：cryptography(C)
```

**不用重新配置**，手机号、token、网关地址全部沿用已有的配置项。

---

## 装完怎么验

| 验什么 | 预期 |
|---|---|
| HA 里点新风「开」 | 不再报 `takes from 1 to 2 positional arguments`，日志里没有 `fan/turn_on` 错误 |
| 开完等 10 秒 | 卡片保持「开」，不会自己跳回「关」 |
| 点「关」 | 卡片变关，设备停 |
| 切档位（低/中/高） | 卡片显示对应档位，`windSpeed` 真的变了 |

如果想看网关到底回了什么，日志里搜：

```
回读 N 属性:
```

能看到 `powerSwitch` 的真实回读值，以及合并后最终生效的属性。

---

## 已知限制（不是 bug）

- 网关对个别新风的 `powerSwitch` 回读长期不准，1.0.9 的做法是「以自己下发的为准」。所以如果在**墙面板**上手动关了新风，HA 卡片可能仍显示"开"，直到下一次能读到明确状态为止。这是网关回读能力的限制，集成侧只能选择相信本地记忆。
- `RESYNC_SECONDS = 0`，仍然不轮询。状态实时性靠云端推送，断线才兜底读一次。