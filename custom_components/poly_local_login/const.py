"""常量。"""

from homeassistant.const import Platform

DOMAIN = "poly_local_login"

# 与 manifest.json 保持一致，启动时打进日志，方便确认 HA 里跑的是哪版
VERSION = "1.0.8_login"

PLATFORMS = [Platform.CLIMATE, Platform.SWITCH, Platform.SENSOR, Platform.FAN]

# 手动刷新服务：立刻重读一次全部设备状态，只是单次，不会开启轮询
SERVICE_REFRESH = "refresh_states"

CONF_HOST = "host"
CONF_PORT = "port"
CONF_HOST_SN = "host_sn"
CONF_SI = "si"
CONF_USER_UNIQUE = "user_unique"
CONF_APP_KEY = "app_key"
CONF_APP_SECRET = "app_secret"
# 云端推送用的登录 token（来自保利智家 App 的登录态）。
# 实测：broker 会校验 si + token，空 token 直接被拒（rc=5）；
# 而只要没被别处的新登录顶掉，这个 token 可以长期复用，不必每天换。
CONF_TOKEN = "token"

# 网关地址没有出厂默认值：每个家庭不一样，由配置流程扫描或手填
DEFAULT_HOST = ""
DEFAULT_PORT = 24313
DEFAULT_APP_KEY = "0e71bdeec1089eff"
DEFAULT_APP_SECRET = "a327414670fffdea655ec4b988988ec7"

# 网关主动上报的主题末段
STATE_REPORT_SUFFIX = "deviceStateReport"

# 云端推送（polymq）：username 里必须带注册过的 si 与有效 token
CLOUD_HOST = "polymq.unisiot.com"
CLOUD_PORT = 51322
CLOUD_APP_KEY = "0e71bdeec1089eff"
CLOUD_PASSWORD_SECRET = "a327414670fffdea655ec4b988988ec7"

# 心跳要早于 keepalive 发出（留 20% 余量），否则抖动一下就被判超时踢下线
CLOUD_KEEPALIVE = 96
CLOUD_PING_EVERY = 80.0

# 上报报文用的是网关自己的产品密钥（从 APK 的 libuiot_screen_click.so 里取得），
# 跟登录用的 poly_app 不是一套。解出来是 {"payload": {"data": {"deviceId": ..,
# "properties": {...}}}}，可以直接按设备增量更新，不必全量回读。
REPORT_APP_KEY = "e0deea8717aa87c2"
REPORT_SECRET = "63275a365c768d7e6974053ee7200937"

# 一次上报到一次取状态之间合并抖动的时间（秒）
DEBOUNCE_SECONDS = 0.3

# 两次回读之间至少隔这么久（秒），防止推送密集时连续读
MIN_REFRESH_INTERVAL = 2.0

# 一分钟内最多回读这么多次，超过就熔断，防止任何一个逻辑缺陷把网关拖死
MAX_REFRESH_PER_MINUTE = 12

# 状态同步周期（秒）。
#
# 实测结论（2026-11-10，抓包 + 行为双重验证）：
#   这个网关只在「执行完一条指令」时发 deviceStateReport 回执，
#   墙面板 / App 造成的状态变化不会在本地总线上广播。
#   所以外部变化只能靠周期性全量读取兜回来，没有别的办法。
#
# 状态实时性现在由云端推送提供（见 cloud.py），这个周期只是兜底：
# 万一云端 MQTT 抖动漏了几条，10 分钟内会自己对齐。
# 一次读 = 83 个设备 / 约 22KB / 2.0 秒。设 0 表示完全关掉周期读。
# 状态同步周期（秒）。1.0.7 起默认 0 = 不设周期定时器。
# 不再是"每 N 秒问一次"，改成事件触发：云端重连后补一次、
# 云端长时间没有任何推送才补一次（CLOUD_STALE_SECONDS）。
RESYNC_SECONDS = 0

# 云端推送掉线时，本地兜底读的间隔（秒）。
# 有推送时不读；没推送时最多这么久补一次，避免干等。
CLOUD_FALLBACK_POLL = 60

# 云端明明连着、却这么久一条推送都没有，才认为是"连着不发货"，补读一次。
CLOUD_STALE_SECONDS = 1800

# 下发控制后补一次确认读的延迟
# 3h1 空调开机要几秒才回状态，确认读太早会把卡片刷回"关"
CONFIRM_DELAY_SECONDS = 6

HVAC_TYPE = "intelligentHvac"

# 新风机：只有风速与空气指标，没有模式和温度
FRESH_AIR_MODEL = "hvac_thermostat_3h1_e3_child_fair_power"
LIGHT_TYPE = "intelligentLighting"
SAFEGUARD_TYPE = "intelligentSafeguard"
