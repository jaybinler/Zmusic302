export type Mapping = {
  name: string;
  enabled: boolean;
  local_enabled: boolean;
  nas_local_dir: string | null;
  mount_115_dir: string | null;
  remote_115_dir: string;
};
export type Config = {
  server: {
    proxy_port: number;
    admin_port: number;
    upstream: string;
    timeout_seconds: number;
  };
  tgtodrive: { base_url: string; token_file: string; cookie_field: string };
  cache: { file_id_ttl_seconds: number; directory_ttl_seconds: number };
  log_days: number;
  log_titles: boolean;
  sync_115: boolean;
  check_enabled: boolean;
  check_minutes: number;
  playback: {
    cdn_hosts: string[];
    concurrency: number;
    queue_size: number;
    queue_timeout_ms: number;
  };
  mappings: Mapping[];
};
export type Snapshot = {
  account: { state: "empty" | "ready" | "broken"; version: string };
  config: Config;
  revision: string;
  ports: number[];
  version: string;
  started: number;
  token_present: boolean;
  permissions: { uid: number | string; gid: number | string; error?: string };
};
export type Entry = {
  trace: null | {
    start: number;
    end: number;
    client: string;
    method: string;
    authMode?: "password" | "encoded" | "token" | "missing" | "invalid";
    upstreamStatus?: number;
    active?: number;
    queued?: number;
    duplicateRange?: boolean;
    busyReason?: "full" | "timeout" | "duplicates" | "signing";
    artKey?: string;
    artFallback?: string;
    providerStatus?: Partial<Record<"auth" | "find" | "sign", number>>;
    signRetry?: number;
    ranged: boolean;
    joined?: boolean;
    track?: {
      artist?: string;
      album?: string;
      art?: string;
      filename: string;
      size: number;
    };
    cover?: {
      declared: string;
      actual?: string;
      bytes?: number;
      reason?: "blocked" | "limit" | "empty" | "unknown";
    };
    report?: "submit" | "playing" | "unspecified";
    stages: Record<string, number>;
  };
  related?: Entry;
  seq: number;
  ts: number;
  rid: string;
  route: string;
  media: number;
  song: string;
  title: string;
  status: number;
  code: string;
  ms: number;
  hit: number | null;
};
export type Stats = {
  comparison: { hit: number; samples: number; average: number }[];
  unknown: { route: string; requests: number; last: number }[];
  hourly: {
    hour: number;
    total: number;
    ok: number;
    hits: number;
    attempts: number;
    dirHits: number;
    dirQueries: number;
    peak: number;
    queuePeak: number;
    busy: number;
    duplicates: number;
    joined: number;
    duration: number;
  }[];
  now: number;
  hours: number;
  checking: string[];
  playbackAlerts: Record<string, string>;
  checks: Record<string, { ts: number; code: string; ms: number }>;
  count: number;
  bytes: number;
  hosts: { host: string; seen: number; sources?: string }[];
};
export const messages: Record<string, string> = {
  no_snapshot: "没有可用的逐曲快照，旧版任务无法还原",
  selection_changed: "筛选范围已变化，请刷新后重新确认",
  local_disabled: "未配置 NAS 只读目录",
  no_task: "任务不存在或无法继续",
  read_failed: "读取失败",
  invalid_library: "资料库损坏或版本不兼容",
  task_missing: "扫描快照已清理或当前资料库无权访问",
  scope_mismatch: "请使用当前分区对应的极音乐账号，并选择曲目",
  invalid_audio: "旧记录未区分音频解析失败原因",
  invalid_audio_format_mismatch: "文件头与扩展名不符",
  missing_verified_detail: "请先核实当前分区的曲目详情",
  acoustid_app_invalid:
    "应用密钥无效。请从注册应用后的详情页复制应用密钥，个人 API Key 只能填在用户密钥栏。",
  acoustid_user_invalid:
    "用户密钥无效。请从个人 API Key 页面重新复制，或切换到短码授权。",
  acoustid_user_required: "缺少用户密钥。请填写个人 API Key，或使用短码授权。",
  acoustid_same_keys:
    "两栏填写了相同的密钥。请分别使用应用密钥和个人用户密钥。",
  acoustid_link_denied:
    "短码申请被拒绝。请检查应用密钥及应用权限，个人 API Key 不能用于生成短码。",
  acoustid_auth_denied:
    "AcoustID 拒绝了授权请求。请分别检查应用密钥和用户密钥，并确认应用仍有访问权限。",
  acoustid_rate: "AcoustID 请求过于频繁。",
  acoustid_cooling: "AcoustID 暂停接受重试。",
  acoustid_timeout: "连接 AcoustID 超时。请检查 NAS 网络连接。",
  acoustid_network: "无法连接 AcoustID。请检查 NAS 的网络、DNS 和 HTTPS 访问。",
  acoustid_unavailable: "AcoustID 服务暂时不可用。",
  acoustid_response: "AcoustID 返回了无法识别的响应，请稍后重试。",
  acoustid_pending: "此密钥仍在等待授权，请先在 AcoustID 确认关联。",
  acoustid_unknown:
    "用户密钥无效或已更换。请重新获取个人 API Key 或使用短码授权。",
  acoustid_declined: "用户已拒绝授权。如需关联，请重新生成短码。",
  acoustid_revoked: "授权已撤销。请重新关联或填写有效的用户密钥。",
  acoustid_expired: "授权已过期。请重新生成短码或更新用户密钥。",
  source_credentials: "请核对来源授权及服务端凭据",
  worker_failed: "平台子进程启动失败或异常退出，请检查运行环境后重试",
  worker_limit: "平台返回数据过大，已停止本次读取",
  cover_limit: "封面超过大小限制",
  lyric_mismatch: "歌词与曲名、歌手或时长不符",
  preview_required: "请先读取该候选的详情",
  source_restricted: "平台限制匿名访问，请稍后重试或选用其他来源",
  source_cooling: "来源暂时退避，稍后可重试",
  source_rate: "来源请求限流，请稍后重试",
  source_unavailable: "来源服务暂时不可用，请稍后重试",
  validation_export_mismatch:
    "移除敏感信息后验证结果发生变化，无法生成可复现的分析包。请导出脱敏汇总。",
  no_samples: "当前批次没有仍需补全且未受保护的样本",
  fpcalc_missing: "当前环境缺少 fpcalc，请检查镜像或工具路径",
  source_disabled: "请先启用至少一个检索来源",
  invalid_keyword: "请使用曲名和歌手检索，移除路径或敏感参数",
  invalid_audio_tags: "标签解析异常",
  invalid_audio_container: "音频容器解析异常",
  invalid_audio_no_frame: "有限探测范围内未找到音频帧",
  invalid_range: "未返回正确的文件区间",
  range_limit: "已触发局部读取上限",
  identity_changed: "文件身份变化，待确认",
  empty_scan: "未返回歌曲，请核实空关键词搜索支持情况",
  repeated_page: "上游重复返回同一页，扫描已停止",
  unsupported_format: "暂不支持此格式",
  ok: "成功",
  config_mount: "请挂载整个 /config 目录，配置文件不能是独立挂载或符号链接",
  config_readonly: "无法在 /config 创建或替换文件，请检查读写挂载及目录属主",
  backup_readonly: "无法写入 /config/backups，请检查备份目录属主及写权限",
  network_error: "网络连接失败，请检查 DNS 和服务可达性后重试",
  song_missing: "歌曲 ID 失效或不存在",
  method: "不支持的请求方法",
  unknown_route: "未支持的接口",
  session_expired: "115 会话过期，请检查 TgtoDrive 登录",
  login_failed: "账号、密码或初始化码有误",
  short_password: "密码至少 12 位",
  login_required: "会话已过期",
  slow_down: "尝试过于频繁，请稍后再试",
  field_locked: "字段已锁定，请解锁后再修改",
  invalid_input: "请检查必填项及输入长度",
  lan_only: "请使用 NAS 内网 IP 直连",
  unapproved_host: "CDN 域名尚未批准",
  non_public_target: "目标没有解析到公网地址",
  file_mismatch: "网盘副本大小不一致",
  signed_file_mismatch: "签名文件身份不符",
  not_found: "网盘中未找到目标",
  unmapped: "未匹配启用的目录",
  sign_decode_failed: "无法解密签名响应",
  timeout: "上游超时",
  account_changed: "保存的极音乐账号已变更，请刷新页面后重试",
  account_unreadable:
    "无法读取极音乐凭据，请检查服务地址、密钥或在系统设置中重新保存",
  account_write_failed: "无法写入凭据，请检查 NAS 数据目录权限及剩余空间",
  config_changed: "配置已变更，请刷新页面",
  port_in_use: "端口已占用",
  config_invalid: "配置校验失败",
  storage_error: "检查配置目录和数据目录的写权限",
  edit_host_offline: "更换主机请直接修改 NAS 上的 YAML 并重启，以保护凭据",
  https_required: "不能降级 HTTPS",
  token_unavailable: "检查令牌文件和权限",
  cookie_field: "检查 Cookie 字段路径",
  song_denied: "极音乐拒绝访问该歌曲",
  invalid_auth: "鉴权参数格式异常或方式不受支持",
  unauthorized: "极音乐拒绝鉴权或访问",
  cover_missing: "极音乐未找到封面资源",
  cover_inactive: "本地封面引用无效或接管已关闭",
  cover_identity: "歌曲文件身份不一致，已停止封面回退",
  cover_stale: "本地封面版本已变更，请刷新播放器曲库",
  cover_unavailable: "本地封面内容缺失",
  cover_corrupt: "本地封面无法解码",
  cover_database: "封面资料库读取失败",
  cover_error: "封面接管异常",
  provider_response: "取链服务返回异常状态",
  busy: "请求繁忙",
  upstream_error: "请检查网络和上游响应",
  missing_auth: "请填写媒体库账号、密码和查询内容",
  sign_failed: "签发直链失败",
  list_failed: "115 目录读取失败",
  cache_error: "缓存数据库不可用",
  invalid_target: "无效的 CDN 主机",
  invalid_cdn_rule:
    "请输入完整域名或 *.example.org 形式的规则，不支持公共后缀、IP、协议或路径",
  invalid_cover: "封面格式异常",
  metadata_status: "极音乐上游响应异常",
  ambiguous: "存在多个同名文件",
  authorization_unavailable: "授权服务不可用",
  token_rejected: "TgtoDrive 拒绝令牌，请核对或更新后复检",
  invalid_token_file: "令牌文件为空或格式错误",
  invalid_path: "路径必须为绝对路径，不可含点段或尾斜杠",
};
/** 仅向本端口的管理接口发送当前标签页的短期会话。 */
export function headers() {
  return { Authorization: "Bearer " + (sessionStorage.token || "") };
}
/** 管理端展示受限的字段摘要，不携带歌词或图片正文。 */
export type TagComparison = {
  before: string;
  after: string;
  dateBefore?: string;
  dateAfter?: string;
  fields: {
    field: string;
    planned: boolean;
    conflict: boolean;
    original: string;
    expected: string;
    actual: string;
  }[];
};

/** 仅允许明确标记为单曲问题的错误继续批量处理。 */
export class CopyFailure extends Error {
  readonly stopBatch: boolean;
  readonly comparison?: TagComparison;
  constructor(message: string, stopBatch: boolean, comparison?: TagComparison) {
    super(message);
    this.comparison = comparison;
    this.stopBatch = stopBatch;
  }
}

/** 统一错误处理，禁止把请求正文写入 URL。 */
export async function api<T = any>(
  path: string,
  body?: unknown,
  signal?: AbortSignal,
): Promise<T> {
  const r = await fetch("/api/" + path, {
    signal,
    headers: { ...headers(), "Content-Type": "application/json" },
    method: body ? "POST" : "GET",
    body: body ? JSON.stringify(body) : undefined,
  });
  const d = await r.json();
  if (!r.ok) {
    if (path === "writeback" && d.problem)
      throw new CopyFailure(
        d.error,
        d.problem.stop !== false,
        d.problem.comparison,
      );
    if (d.error === "login_required")
      window.dispatchEvent(new Event("expired"));
    if (
      path === "validation" &&
      typeof d.error === "string" &&
      d.error.startsWith("acoustid_")
    ) {
      const wait =
        Number.isInteger(d.retryAfter) && d.retryAfter > 0
          ? "请在 " + d.retryAfter + " 秒后重试。"
          : "";
      throw Error((messages[d.error] || "AcoustID 请求失败，请重试。") + wait);
    }
    throw Error(
      [messages[d.error] || d.error, d.field, d.reason]
        .filter(Boolean)
        .join("　"),
    );
  }
  return d;
}
/** 将事件时间转换为本地时区。 */
export function when(t: number) {
  return new Date(t * 1000).toLocaleString("zh-CN", { hour12: false });
}
/** 格式化文件字节数。 */
export function size(n: number) {
  return n > 1048576
    ? (n / 1048576).toFixed(1) + " MB"
    : Math.ceil(n / 1024) + " KB";
}

/** 为一次提交生成随机标识，兼容通过局域网 HTTP 打开的控制台。 */
export function requestId() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), (v) =>
    v.toString(16).padStart(2, "0"),
  ).join("");
}

/** 仅格式化服务端生成的说明，保留请求参数和统计键的原值。 */
export function displayNote(text?: string) {
  return text?.replaceAll(" \u00b7 ", "　");
}
