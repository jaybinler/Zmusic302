# ZMusic-302 0.3.0 · 极音乐助手

保留极音乐媒体库和极空间原生挂载，音流通过播放端口访问 Subsonic。网关用当前用户的 getSong 鉴权，匹配 115 文件，仅返回短时 HTTPS 直链或错误。播放首跳 302 不代表完整播放。无需挂载音乐盘、Docker 套接字或运行额外数据库。

## 0.3.0 音乐资料库

升级前停容器，一致备份 config、data、Compose 和 .env，记录当前镜像摘要。沿用 0.2.3 的配置与挂载。使用本地构建或核对过提交的镜像，Python 环境需同步安装 requirements.txt 中的 mutagen。回滚到 0.2.3 时停容器并恢复升级前副本和对应镜像。不要覆盖原曲。

1. 在可信内网进入「音乐资料库 → 扫描任务」，填写临时极音乐账号和密码，先用一首已授权的歌曲 ID 执行「按 ID 调查单曲」。检查最近任务中的标签流量、失败原因。仅在已核准的 CDN 域名上读取原曲。
2. 全量扫描使用空关键词 search3 分页，再用 getSong 核实详情和未返回的旧 ID。增量扫描也遍历分页，只补查新增或搜索信息变化的记录。空结果、重复页会停止扫描，请与极音乐实际数量核对。空关键词不受支持时仍可按 ID 调查。扫描本身不读取原曲。
3. 选中最多 100 首后，「读取标签」读取 115 的 MP3、FLAC、M4A。「对照调查」还检查搜索、详情、封面和两种歌词接口。单文件按 64 KiB 分块，最多 8 MiB，取链与读取共用 30 秒预算，仅接受匹配的 206 区间。统计为读取器收到的有效区间正文及部分失败传输，不等于 NAS 总流量。大封面可能超限，预览仅保留识别成功且不超过 2 MiB 的内嵌图片。MP3 时长仅在首块可识别音频帧时估算。
4. 点击曲名查看各来源，人工登记极音乐界面和音流实际显示结果。进程内网关对照不覆盖外部反代。调查报告按已验证来源统计，待确认曲目排除在外。首次差异只表示可比较的观测点出现变化。列表摘要可保留历史值，核验以对照表为准。
5. 同时只运行一个任务，暂停和取消在检查点生效。重启后中断的任务需重新认证发起。被动采集跟随日志歌名开关，默认关闭，队列满时丢弃。关闭开关不删除已有资料。内网管理员可切换所有分区，分区按上游地址和账号区分。资料不写回 Subsonic 响应。

「资料库维护」检查独立的 `/data/library.db`，备份到 `/data/library-时间戳.bak`。恢复会替换所有分区，执行前自动再备份。备份含音乐信息，需自行控制保留数量和磁盘空间。若损坏到管理页无法打开，请停容器，保留故障文件及其日志副本，在干净的数据目录副本中用已核验的备份替换 library.db，保持原运行用户读写权限，再启动验证。清除文件缓存不会清除资料库。

## 0.2.3 升级与部署

先停止容器并备份 config、data、Compose 和 .env。原有 0.2.2 配置可直接启动，新版保存配置后会写入检测开关及间隔。回滚时恢复旧 YAML 和 Compose，镜像固定为 `ghcr.io/jaybinler/zmusic302:sha-2501e8f0de1a6b0b9242ea1405f4daaf3eed604a`。升级前确认镜像已经发布，也可使用本地构建的新版镜像。

主服务通过 Compose 读取 .env 的 PUID 和 PGID，默认均为 10001。选用有相应 NAS 权限的非 root 数字 ID，修改后重建容器。仅更新镜像的旧项目需要同步 compose.yaml 才能使用自定义身份。后台加载及保存时会在配置目录和 backups 下试写、清理临时文件，检查替换能力。请挂载整个配置目录。

**可选的首次初始化** 仅用于本应用独占的新目录。先核对两个目录的实际挂载位置。以下命令运行一次独立的离线容器，仅调整 /config 和 /data 两个目录本身的属主，不递归处理内容，不挂载 secrets。仅在需要时执行。

```bash
docker compose -f compose.yaml -f compose.init.yaml --profile init run --rm --no-deps init
```

已有实例更换身份时，需在 NAS 核对配置文件、backups、SQLite 及其 WAL 文件的读写权限，并单独确认令牌可读。初始化不会更改 ACL 和已有文件权限。主服务仍以只读根文件系统、移除所有 capabilities 的方式运行。

### 管理台使用

- 首页可选 6、24、72 小时。卡片和图表使用同一滚动窗口，首尾时段可能不足整段。实际可见历史受日志保留天数限制。点击或悬停查看各时段成功数和异常数。
- 直链请求与播放上报分开展示。两类各取最近 50 条，按相同匿名曲目标识、相差不超过 15 分钟匹配最近一条。多设备可能同时播放同曲，关联仅供排查。日志跳转诊断可带入曲名搜索，只有匿名标识时需手动选曲，返回可继续原筛选。
- 开启曲名记录后，新日志会记录极音乐曲名、歌手、专辑、文件名和大小。仅复用已收到且不超过 256 KiB 的小封面，最多 32 张，保存在内存中。关闭后隐藏历史日志里的曲目信息并清空封面，旧记录按保留期清理。文件缓存管理和手动诊断仍按功能展示路径。
- 单曲诊断中的对照测速会实际向极音乐及 115 请求两次，分别鉴权、定位和签发，可能消耗服务配额。不清空缓存，首次也可能命中。测速不计入播放和缓存命中率。目录查询按实际查找的目录层级统计，文件命中时一般无需查目录。升级前没有目录统计数据。
- 服务连接可逐项或全部检测。定期检测默认关闭，间隔默认 30 分钟，可设 5 至 1440 分钟。开启后由管理服务计时，关闭浏览器仍生效。检查结果按服务更新，播放时发现令牌或会话异常也会提醒，复检成功解除。配置更改和重启清空旧状态。检测 115 只读根目录，不验证全曲播放。

## 0.2.2 变更与验收

从 0.2.1 升级无需更改配置、数据库结构、端口或挂载。部署前备份 config 和 data，确认目标镜像对应 0.2.2。回滚到 0.2.1 可使用原镜像。以下检查需在部署后完成。

- 在音流刷新媒体库，确认 GET 请求 getScanStatus 和 getScanStatus.view 的响应与极音乐直连一致。上游仍负责鉴权，startScan 继续拒绝。
- 对照此前异常的专辑封面。网关按文件头纠正 JPEG、PNG、GIF、WebP 之间的声明错误，不做完整图片解码。运行日志展开「客户端 / 详情」可查声明、文件头和已读取的完整响应大小。空图片、未知文件头、超限或不允许的响应仍会拒绝。
- 同一配置、用户、客户端、曲目、映射路径、大小和 UA 的媒体请求，分别通过 getSong 后可共享尚未结束的 115 取链与 CDN 校验。后加入的请求显示「并发合并」及等待耗时，不计作文件缓存命中。任务结束后不再复用链接。媒体请求仍限制为 4 个处理中、8 个排队，超出返回 503 busy。
- 小米 15 Pro 上音流 1.39 调整应用省电为「无限制」后，用户在 0.2.1 实测后台播放 20 分钟未再卡住。若复发，按下方流程记录时间线。

## 从 0.2.0 升级与锁屏切歌排查

保留挂载和配置，备份 config 和 data 后执行 `docker compose pull` 和 `docker compose up -d --no-build --force-recreate`。启动会为 SQLite 事件表增加一个可空字段，旧记录标为「旧版记录」，无法补回此前丢弃的接口名。回滚镜像可用 `ghcr.io/jaybinler/zmusic302:sha-81851d5e3b2301c1bce824e0abb0c2cdff49514b`。

在管理端「运行日志」选择「锁屏切歌排查」，不要单独过滤 404。记录歌曲结束、解锁与重新出声的时间，保留前后各一分钟的日志。展开客户端列查看网关收到请求和生成响应的时间（浏览器当地时间）、Range 是否存在及阶段耗时。请求完成后才会入库，阶段计时包含重试，未单列的耗时包含本地处理和等待。缓存对比只统计有命中状态的成功 302，均值基于实际请求，不代表严格对照测速。

- stream 是取链请求，可能来自预加载。scrobble 是客户端上报，无法证明实际出声。匿名曲目标识可对照同一首歌的请求与上报。
- 没有新请求时先检查预加载、手机缓存和后台调度。若解锁后才收到下一首的 stream，可对比同一播放队列在亮屏和锁屏下的表现。若锁屏期间已返回 302，需继续核查客户端连接 CDN 的结果。
- 「未知接口」和近 24 小时统计展示受限的短接口名。包含敏感片段或不符合安全格式的路径会隐藏。不要直接放开白名单。日志不保存原始 UA、请求参数、认证信息或签名 URL。客户端标签根据 UA 粗略分类，不用于识别设备。旧版及无法识别的记录无法证明来自音流。
- 管理端启动失败时检查 management_disabled 中的 stage、reason、uid、data_writable 和 config_writable。bind 对应管理端口，database 对应数据库初始化，bootstrap 对应管理初始化，data 对应数据目录。

## 从 0.1.1 升级

1. 保留当前 Compose、原始 config/config.yaml 和镜像标签。不要用示例覆盖原有配置。已有播放端口、TgtoDrive 字段、映射和 CDN 名单均沿用。未配置管理端口时使用 18026，若旧播放端口已是 18026，则管理端口使用 18027。先确认端口空闲。
2. 将 Compose 中的配置目录改为读写，新增 data 读写目录，保留原有只读令牌挂载。目录位置相对于 Compose 项目根目录。只给所选运行身份（默认 UID 10001）配置与数据目录的读写权限，确保令牌可读。可以在极空间文件管理器设置 ACL。
3. 拉取并重建容器，现有 HTTPS 只继续代理播放端口。打开 `http://NAS内网IP:18026`。若后台不可用，请查 management_disabled 日志。数据目录无法写入时保留基础播放，后台和持久化功能不可用。管理端口被占用时仅停用后台。
4. 从 data/bootstrap.txt 读取一次性初始化码，创建独立账号和至少 12 位密码。初始化前重启会更换初始化码，初始化后文件自动删除。也可以在受信任的容器终端执行 `cat /data/bootstrap.txt`。不要截图或分享该值。会话限当前标签页，8 小时后失效；重启或更改密码会注销旧会话。
5. 访问文件缓存页面。若旧版本写有 file_id_ttl_seconds 为 0，升级会保留关闭状态，按需点击「启用 24 小时缓存」并保存。测试同一首歌连续播放两次，在日志比较命中情况、耗时和 302 状态。若切换文件或目录，先清空旧缓存。之后再测 Wi-Fi 与 5G、拖动及上行流量。

```yaml
volumes:
  - ./config:/config:rw
  - ./data:/data:rw
  - ./secrets:/run/secrets:ro
```

```sh
mkdir -p data
chown 10001:10001 data config
chmod 700 data
docker compose pull
docker compose up -d --no-build --force-recreate
```

**管理入口与播放入口分离。** 管理端限内网 IP 或 localhost 直接访问，拒绝公网源、代理头和跨站请求。Host 网络监听所有 IPv4 接口，请用 NAS 防火墙只允许可信管理设备。管理端为 HTTP，不应暴露公网。远程管理可通过受信任的加密隧道访问。会话只在管理页面标签页内保存。不要把 secrets 目录用作其他密钥的存储位置。

## 管理功能

- 运行概览默认显示近 24 小时播放与下载请求、解析成功率、缓存命中率和耗时。服务检测可手动或定期发起，最近结果在重启或配置修改后清空。播放与元数据分别限制为 4、16 并发，队列上限 8、32，最长等候 1.5 秒。
- 目录映射可预览路径、验证已保存的远端目录。单曲诊断使用独立媒体账号按名称搜索或按 ID 解析，不保存密码、不下载音频。诊断结果只显示候选主机，不包含签名 URL。
- CDN 域名精确匹配。未批准的目标记录在待审核列表中，不返回给客户端。公网 DNS 校验不证明域名归属，人工核实后批准并保存。
- 修改配置会原子替换 YAML，保留最近 10 份备份在 config/backups，注释和排版不会保留。管理页只能在同一主机修改服务端口或升级 HTTPS。更换主机、令牌路径请在 NAS 编辑文件并重启。监听端口在重启后生效，其他网页设置保存后生效。外部修改 YAML 后应重启。
- SQLite 在 data/zmusic.db，包含密码校验值、缓存和事件。默认日志保留 7 天，不记录歌名。定位缓存包含网盘路径、文件 ID 与 PickCode，保护好数据目录。禁用缓存可减少文件路径留存。每次播放重新鉴权、取链并核对文件 ID、名称、大小和 PickCode。目录移动、同路径替换或重复文件在缓存过期前可能无法及时发现。旧签名身份失配会清理并重新查找一次。登录 Cookie、完整 URL、音频均不写入数据库。
- 回滚时恢复升级前的 YAML 和 Compose，将 image 固定为 `ghcr.io/jaybinler/zmusic302:sha-2501e8f0de1a6b0b9242ea1405f4daaf3eed604a` 后重新拉取和创建。旧版不能读取新增字段。保留 data 便于重新升级。

## 1. NAS 上准备

解压后进入包含 compose.yaml 的目录。需要 Linux Docker Engine、Compose v2、可拉取 Python 3.11 基础镜像和 Python 依赖的网络。压缩包是可构建项目，不含镜像。仅首次初始化时执行以下命令，已有配置或密钥请保留。

```sh
mkdir -p config secrets data
test -f config/config.yaml || cp config.example.yaml config/config.yaml
test -e secrets/tgtodrive_token || touch secrets/tgtodrive_token
chmod 700 secrets
chown 10001:10001 config data secrets secrets/tgtodrive_token
chmod 400 secrets/tgtodrive_token
chmod 700 config data
chown 10001:10001 config/config.yaml
chmod 600 config/config.yaml
```

使用具有相应文件管理权限的 NAS 账户操作。容器默认以 UID 10001 运行，需要能读取挂载文件。若 NAS 有 ACL，单独授予该 UID 读取权限。令牌未获授权前保持空文件。**不要把令牌、Cookie、认证查询串或完整直链发到聊天或工单中。**

在 NAS 本地编辑 config/config.yaml，示例值均须核实。nas.example.invalid 和 EXAMPLE_DISK 是不可直接使用的占位符。

- server.upstream 填极音乐根地址，示例 8025，不能指向新网关或旧反代。tgtodrive.base_url 填可信管理服务根地址。不要带尾部斜线。优先 HTTPS 或同机受保护网络。明文 HTTP 示例仅供受信隔离环境。
- server.proxy_port 示例 18025，server.admin_port 示例 18026。Compose 使用 Linux host 网络，监听所有接口，启动前确认端口空闲，使用 NAS 防火墙限制访问。只需要改 YAML 并重启。host 网络与宿主共享网络命名空间，避免授予其他容器权限。不要直接将此 HTTP 端口开放到公网。
- mappings[].mount_115_dir 必须和极音乐返回的绝对路径前缀一致。remote_115_dir 是 115 内真实目录，禁止全盘根。目录不要写尾斜杠。启用 local_enabled 后需填写 nas_local_dir，纯本地组的 mount_115_dir 可设为 null。完整目录段最长匹配，拒绝冲突、越界及缺失大小。
- playback.cdn_hosts 初始为空，有数据目录时会发现并拦截未经批准的主机。核实域名后逐个填入完整小写主机名，不要写协议、路径、通配符或 IP。只允许经过独立验证且不指向本服务的 115 CDN。
- cache.file_id_ttl_seconds 默认 86400 秒，目录默认 43200 秒，文件有效期 0 表示暂停全部缓存，禁止缓存签名地址。禁止打开中转及转码。手工编辑后重启。配置冲突或不安全配置会拒绝启动。

## 2. 拉取镜像或本地构建

GitHub Actions 在 main 分支推送时先跑测试，再发布 Linux amd64 镜像。latest 对应最近成功发布，固定版本可使用 sha- 加完整提交哈希。若 GHCR 包为私有，须先以有读取权限的账号登录 ghcr.io。未开放包权限时可使用下方本地构建方式。

```sh
docker compose pull
docker compose up -d --no-build
```

本地构建方式如下。

```sh
docker compose config -q
docker compose build
docker compose up -d
docker compose ps
docker compose logs --tail 30 zmusic302
```

极空间图形界面可用 Compose 项目目录构建，若界面仅支持拉取已有镜像，需先在支持 Docker 的机器构建并导入同名镜像。健康检查 /healthz 只表示进程存活及是否配置 CDN，不验证账号。普通请求先用局域网地址测试，音流选择 Subsonic、原音，关闭预缓存、边听边存和转码。使用独立媒体库账号。当前支持 GET 的 u、t、s、v、c 认证组合。仅播放/下载支持 HEAD，表单 POST 返回 405。

网关忽略音流请求的 `format` 和 `maxBitRate`，鉴权和文件校验通过后始终跳转到 115 原文件。移动网络即使设置为 192 kbps，也会按原文件消耗流量，播放器需要支持原始编码。拖动进度使用客户端与 CDN 之间的 HTTP Range。

## 3. 逐步验证

进入交互终端，使用实际音流 User-Agent 替换示例 UA，歌曲 ID 可换成实际搜索结果。命令在终端内提示输入认证查询串，例如 u、t、s、v、c 组成的 URL 编码参数，不带问号。请勿把认证串放入命令行。以下占位符需要替换为你有权访问的歌曲 ID。

```sh
SONG='替换为实际歌曲ID'
UA='替换为真实播放器UA'
docker compose exec zmusic302 python -m zmusic.probe lookup "$SONG" --ua "$UA"
```

lookup 只查极音乐并映射，请核对原文件字节数。若 ID 已变更先在极音乐重新查询。不要使用不受信的极音乐地址。

确认管理员已授权后，核对本机 TgtoDrive OpenAPI 是否允许独立容器调用 POST /api/115/openapi-cookie。确认路径和字段后把 Bearer 令牌本体写入 secrets/tgtodrive_token，不带 Bearer 前缀。tgtodrive.cookie_field 的 data.cookie 仅为示例，按实际 JSON 层级修改。支持包含 UID、CID、SEID 的 Cookie 字符串。若限内置插件使用，请停止联调。凭据文件通过只读挂载注入，若替换了文件本身，请重建容器以刷新挂载。

```sh
docker compose up -d --force-recreate
docker compose exec zmusic302 python -m zmusic.probe resolve "$SONG" --ua "$UA"
```

resolve 会向 TgtoDrive 请求本轮授权，通过 115 目录列表逐层比对文件名、目录、大小与唯一性，再调用取链接口复核文件 ID、PickCode、文件名、大小。每层最多 40 页，每页请求 500 条，超过限制或超时即失败。只显示候选主机名，不下载音频。检查候选域名归属，确认后加入 cdn_hosts，不能仅凭程序打印的主机名信任目标。若返回 HTTP 或要求账号 Cookie，停止测试，不能把 Cookie 发给手机。

```sh
docker compose restart zmusic302
docker compose exec zmusic302 python -m zmusic.probe first "$SONG" --ua "$UA"
```

first 顺序发起八次请求，分别覆盖 stream、stream.view、download、download.view 的普通 GET 和 Range。不会跟随跳转。逐项要求首跳 302、零长度和已核准的 HTTPS 公网目标。遇到失败停止，按请求编号查看日志，避免频繁重试。不要启用包含查询串或 Location 的代理访问日志。

## 4. 现场验收和回滚

- P01 检查上述首跳。网关返回音频 200 或 206 为失败。
- P02 分别测试错误认证、移除映射、大小不符、超时。检查极音乐端没有收到任何对应的 stream 或 download。普通元数据 HTTP 200 仍需检查 Subsonic 业务状态。
- P03 仅向受保护 HTTPS 入口转发，保持原始 Location，不跟随跳转。手机关闭 Wi-Fi 及回家 VPN，清除歌曲缓存，在 5G 下播放、拖动、切歌、重播。核对手机连接 115 CDN 且 NAS 没有相应音频上行。若跳转后 CDN 拒绝，网关无法看到最终响应，须检查 UA、签名有效期、IP 和 Cookie 依赖。未通过则关闭外网入口。
- P04 测试过期、网络切换和 UA 改变。M01 对照极音乐检查搜索、专辑、收藏、封面、歌词和歌单。未列入白名单的接口返回 404。仅在 P01、P02、P03 全通过后评估发布。
- 回滚使用 docker compose down，恢复之前的配置和音流入口。撤销不再需要的后台令牌，不影响原音乐文件和旧服务。

## 5. 排错与开发

| 分类 | 检查项 |
|---|---|
| missing_auth / song_denied | 独立媒体库账号、认证参数及歌曲权限 |
| unsupported_time_offset | 原文件直链无法按秒裁切，请使用支持 Range 的播放模式 |
| invalid_path / unmapped | 极音乐返回的绝对路径及完整前缀 |
| token_unavailable / invalid_token_file | 挂载权限、令牌是否为空 |
| cookie_field / cookie_format | 授权范围、JSON 字段及 Cookie 结构 |
| session_expired | 115 目录接口返回 990001，请检查 TgtoDrive 的 115 登录状态 |
| sign_decode_failed | 直链响应解密或解析失败，请核对镜像版本及响应格式，勿公开原始响应 |
| list_failed / provider_response | 115 服务、账号状态及接口兼容性 |
| ambiguous / file_mismatch / signed_file_mismatch | 同名文件、大小和签名文件身份 |
| invalid_target / unapproved_host / non_public_target | HTTPS、精确白名单及 DNS，使用真实公网解析 |
| timeout / busy | 目录规模、上游延迟、总超时及播放与元数据队列 |
| upstream_error | 网络、JSON 结构或签名解码异常。网关不打印敏感原文 |

Python 3.11 本地测试使用独立虚拟环境。前端使用 Node 24，交互测试需要 Windows Edge 或 Linux Chrome。requirements.txt 为 Linux amd64 解析的版本锁定清单。解析器使用 HTTPX 和 p115cipher，不加载完整 p115client。第三方协议可能变化。测试中模拟授权、文件列表及签名响应，实际启动本地 HTTP 服务检查健康状态和脱敏。测试不访问真实 NAS。

```sh
python -m pip install -r requirements.txt pytest
python -m pytest -q
cd web
npm ci
npm run build
npm test
cd ..
python -m zmusic config.example.yaml
```
