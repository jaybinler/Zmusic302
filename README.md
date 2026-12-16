# ZMusic-302 0.1.1 · 单曲验证版

适用于极空间 Z4Pro+ Linux Docker。保留极音乐和原生挂载，音流连新入口。网关用同一用户的 getSong 结果定位 115 文件，仅返回短时 HTTPS 跳转或错误。无需挂载音乐盘、Docker 套接字，也不修改旧 18025 服务。

**本版未通过真实 5G 发布验收。** 未确认本机 TgtoDrive 的响应结构、115 账号接口兼容性或跨 IP 签名限制。先在可信内网测试。管理 UI、SQLite 缓存、元数据补全及表单 POST 尚未交付。验证版固定关闭缓存，每次重新鉴权并定位。HTTP 302 只证明首跳成功。

## 1. NAS 上准备

解压后进入包含 compose.yaml 的目录。需要 Linux Docker Engine、Compose v2、可拉取 Python 3.11 基础镜像和 Python 依赖的网络。压缩包是可构建项目，不含镜像。仅首次初始化时执行以下命令，已有配置或密钥请保留。

```sh
mkdir -p config secrets
test -f config/config.yaml || cp config.example.yaml config/config.yaml
test -e secrets/tgtodrive_token || touch secrets/tgtodrive_token
chmod 700 secrets
chown 10001:10001 secrets/tgtodrive_token
chmod 400 secrets/tgtodrive_token
chmod 755 config
chmod 644 config/config.yaml
```

使用具有相应文件管理权限的 NAS 账户操作。容器以 UID 10001 运行，需要能读取挂载文件。若 NAS 有 ACL，单独授予该 UID 读取权限。令牌未获授权前保持空文件。**不要把令牌、Cookie、认证查询串或完整直链发到聊天或工单中。**

在 NAS 本地编辑 config/config.yaml，示例值均须核实。nas.example.invalid 和 EXAMPLE_DISK 是不可直接使用的占位符。

- server.upstream 填极音乐根地址，示例 8025，不能指向新网关或旧反代。tgtodrive.base_url 填可信管理服务根地址。不要带尾部斜线。优先 HTTPS 或同机受保护网络。明文 HTTP 示例仅供受信隔离环境。
- server.proxy_port 示例 18026。Compose 使用 Linux host 网络，监听所有接口，启动前确认端口空闲，使用 NAS 防火墙限制访问。只需要改 YAML 并重启。host 网络与宿主共享网络命名空间，避免授予其他容器权限。不要直接将此 HTTP 端口开放到公网。
- mappings[].mount_115_dir 必须和极音乐返回的绝对路径前缀一致。remote_115_dir 是 115 内真实目录，禁止全盘根。目录不要写尾斜杠。启用 local_enabled 后需填写 nas_local_dir，纯本地组的 mount_115_dir 可设为 null。完整目录段最长匹配，拒绝冲突、越界及缺失大小。
- playback.cdn_hosts 初始为空，播放鉴权成功后返回 503 cdn_not_configured。核实域名后逐个填入完整小写主机名，不要写协议、路径、通配符或 IP。只允许经过独立验证且不指向本服务的 115 CDN。
- cache.file_id_ttl_seconds 本版只接受 0，禁止缓存签名地址。禁止打开中转及转码。所有配置变更先备份，再重启。配置冲突或不安全配置会拒绝启动。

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
| timeout / busy | 目录规模、上游延迟、总超时及最多四个并发请求 |
| upstream_error | 网络、JSON 结构或签名解码异常。网关不打印敏感原文 |

Python 3.11 本地测试使用独立虚拟环境。requirements.txt 为 Linux amd64 解析的版本锁定清单。解析器使用 HTTPX 和 p115cipher，不加载完整 p115client。第三方协议可能变化。测试中模拟授权、文件列表及签名响应，实际启动本地 HTTP 服务检查健康状态和脱敏。测试不访问真实 NAS。

```sh
python -m pip install -r requirements.txt pytest
python -m pytest -q
python -m zmusic config.example.yaml
```
