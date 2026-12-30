import { useEffect, useState } from "react";
import { Plus, Search, Save, Trash2, ShieldCheck } from "lucide-react";
import {
  api,
  when,
  size,
  messages,
  type Stats,
  type Snapshot,
  type Config,
} from "./api";
import { Panel, Button, Field, Toggle, notify } from "./ui";
import { AccountSettings, useMusicAccount } from "./account";
import { Pages, Checks } from "./monitor";
import { PlayerComparison, type Comparison } from "./overlay";

type Props = {
  snap: Snapshot;
  stats: Stats;
  update: (v: Snapshot) => void;
  refresh: () => void;
  page: string;
};
type Song = { title: string; artist: string; id: string; size: number };
type Result = {
  samples?: {
    hit: number | null;
    stages: Record<string, number>;
    ms: number;
  }[];
  host: string;
  approved: boolean;
  title: string;
  path: string;
  size: number;
  steps: { step: string; ms: number }[];
};

/** 按名称搜索或按 ID 诊断，只在组件生命周期内保留输入。 */
export function Diagnostic({
  account,
  refresh,
  seed,
}: {
  refresh: () => void;
  account: Snapshot["account"];
  seed?: string;
}) {
  const music = useMusicAccount(account, true);
  const [comparison, compare] = useState<Comparison>();
  const [query, Q] = useState(seed || ""),
    [ua, A] = useState(navigator.userAgent),
    [songs, S] = useState<Song[]>([]),
    [result, R] = useState<Result>(),
    [err, E] = useState("");
  async function run(action: string, id = query) {
    compare(undefined);
    E("");
    R(undefined);
    try {
      const data = await api("probe", {
        action,
        query: id,
        ...music.auth,
        ua,
      });
      if (action === "overlay") compare(data);
      else if (action === "search") {
        S(data.songs);
        if (!data.songs.length) E("没有匹配歌曲");
      } else R(data);
    } catch (e) {
      E(String(e));
    } finally {
      refresh();
    }
  }
  return (
    <>
      {seed !== undefined && (
        <Panel title="来自运行日志" action={<a href="#logs">返回原筛选</a>}>
          <p>
            {seed
              ? "已填入曲名，请搜索并确认曲目。"
              : "日志仅含匿名标识，请搜索并选择曲目。"}
          </p>
        </Panel>
      )}
      <Panel title="查找歌曲">
        <p>仅在可信网络使用。临时账号离开页面后清除。诊断不会下载音乐。</p>
        {music.fields}
        <div className="fields">
          <Field label="播放器 User-Agent" value={ua} set={A} />
          <Field label="歌名或歌曲 ID" value={query} set={Q} />
        </div>
        <div className="actions">
          <Button variant="outline" job={() => run("song")}>
            按 ID 诊断
          </Button>
          <Button variant="outline" job={() => run("overlay")}>
            按 ID 查看播放器返回
          </Button>
          <Button variant="outline" job={() => run("benchmark")}>
            按 ID 对照测速
          </Button>
          <Button job={() => run("search")}>
            <Search />
            搜索歌曲
          </Button>
        </div>
        {songs.map((s) => (
          <div className="check" key={s.id}>
            <div>
              {s.title}
              <small>
                {s.artist}　{size(s.size)}
              </small>
            </div>
            <div className="actions">
              <Button
                variant="outline"
                job={() => run("benchmark", String(s.id))}
              >
                对照测速
              </Button>
              <Button variant="outline" job={() => run("song", String(s.id))}>
                开始诊断
              </Button>
              <Button
                variant="outline"
                job={() => run("overlay", String(s.id))}
              >
                查看播放器返回
              </Button>
            </div>
          </div>
        ))}
        {err && <p role="alert">{err}</p>}
      </Panel>
      {comparison && <PlayerComparison data={comparison} />}
      {result && (
        <Panel title={result.title || "诊断结果"}>
          <p>
            {result.path}　{size(result.size)}
          </p>
          {result.samples && (
            <>
              <p>
                两次分别鉴权，沿用当前缓存，不计入播放统计。横线表示没有该阶段或未启用缓存。
              </p>
              <div className="scroll">
                <table>
                  <thead>
                    <tr>
                      {[
                        "轮次",
                        "文件缓存",
                        "极音乐",
                        "授权",
                        "定位",
                        "签发",
                        "CDN 校验",
                        "总计",
                      ].map((k) => (
                        <th key={k}>{k}</th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {result.samples.map((sample, i) => (
                      <tr key={i}>
                        <td>{i ? "重复" : "首次"}</td>
                        <td>
                          {sample.hit == null
                            ? "—"
                            : sample.hit
                              ? "命中"
                              : "未命中"}
                        </td>
                        {["lookup", "auth", "find", "sign", "cdn"].map((k) => (
                          <td key={k}>
                            {sample.stages[k] == null
                              ? "—"
                              : sample.stages[k] + " ms"}
                          </td>
                        ))}
                        <td>{sample.ms} ms</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </>
          )}
          {!result.samples &&
            result.steps.map((s) => (
              <div className="check" key={s.step}>
                <span>✓ {s.step}</span>
                <b>{s.ms} ms</b>
              </div>
            ))}
          <p>
            CDN　{result.host}
            {"　"}
            {result.approved
              ? "已批准，可进行播放验证"
              : "待审核，请前往 CDN 域名页"}
          </p>
        </Panel>
      )}
    </>
  );
}

type CacheRow = {
  key: string;
  path: string;
  kind: string;
  expires: number;
  size: number;
};

function Cache({ stats, refresh }: Pick<Props, "stats" | "refresh">) {
  const [rows, R] = useState<CacheRow[]>([]),
    [query, Q] = useState(""),
    [offset, O] = useState(0),
    [total, T] = useState(0),
    [rev, V] = useState(0);
  useEffect(() => {
    let active = true;
    const timer = setTimeout(
      () =>
        api("cache?" + new URLSearchParams({ query, offset: String(offset) }))
          .then((d) => {
            if (active) {
              R(d.entries);
              T(d.total);
            }
          })
          .catch((e) => notify(e.message)),
      200,
    );
    return () => {
      active = false;
      clearTimeout(timer);
    };
  }, [query, offset, rev, stats.count]);
  async function clear(key: string) {
    if (!confirm("确认清除选中的缓存？不会删除音乐文件。")) return;
    await api("cache", { key });
    O(0);
    V((x) => x + 1);
    refresh();
  }
  return (
    <Panel
      title={"定位缓存　" + stats.count + " 条"}
      action={<span>数据库 {size(stats.bytes)}</span>}
    >
      <Field
        label="搜索目录或文件"
        value={query}
        set={(v) => {
          O(0);
          Q(v);
        }}
      />
      <div className="actions">
        <Button variant="outline" job={() => clear("expired")}>
          清理过期
        </Button>
        <Button variant="danger" job={() => clear("all")}>
          清空缓存
        </Button>
      </div>
      {rows.map((r) => (
        <div key={r.key} className="check">
          <div>
            {r.path}
            <small>
              {r.kind === "file" ? size(r.size) : "目录"}　到期{" "}
              {when(r.expires)}
            </small>
          </div>
          <Button
            variant="ghost"
            aria-label="删除缓存"
            job={() => clear(r.key)}
          >
            <Trash2 />
          </Button>
        </div>
      ))}
      {!total && <p>暂无匹配的缓存</p>}
      <Pages offset={offset} set={O} more={total > offset + 50} />
    </Panel>
  );
}

// 草稿中只预览已发现主机，最终授权由服务端重新校验。
function coversHost(rule: string, host: string) {
  return rule.startsWith("*.") ? host.endsWith(rule.slice(1)) : host === rule;
}

function Hosts({
  c,
  edit,
  stats,
  refresh,
}: Pick<Props, "stats" | "refresh"> & {
  c: Config;
  edit: (f: (c: Config) => void) => void;
}) {
  const [input, I] = useState("");
  const hosts = c.playback.cdn_hosts;
  const commonRule = "*.115cdn.net";
  const covered = (rule: string) =>
    stats.hosts.filter((h) => coversHost(rule, h.host)).length;
  async function approve(host: string) {
    host = host.trim().toLowerCase();
    if (!host) return;
    if (hosts.includes(host)) return notify("规则已在列表中");
    const wildcard = host.startsWith("*.");
    await api("host", { host });
    if (
      confirm(
        wildcard
          ? `确认授权 ${host}？将信任 ${host.slice(2)} 下所有层级的子域名，包括未来新增的主机，不含根域。当前发现记录中匹配 ${covered(host)} 个。请先核实整个授权范围的归属。访问时仍逐个校验 HTTPS 和公网地址。`
          : "仅验证了公网 DNS。请独立核实该域名属于 115，确认信任 " +
              host +
              " ？",
      )
    ) {
      edit((v) => v.playback.cdn_hosts.push(host));
      I("");
      notify("已加入草稿，请保存配置");
    }
  }
  const pending = stats.hosts.filter(
    (h) => !hosts.some((rule) => coversHost(rule, h.host)),
  );
  return (
    <>
      <Panel title="可信 CDN" action={<ShieldCheck />}>
        <p>
          输入完整主机名或
          *.example.org。通配符匹配所有层级的子域名，不含根域，也不能用于公共后缀。保存后生效。
        </p>
        <p>
          保存后，暂停中的扫描请先到「扫描任务」点「继续」。若提示配置已变更，请使用同一账号点击「重新授权续扫」。
        </p>
        {hosts.map((host) => (
          <div className="check" key={host}>
            <div>
              <span>{host}</span>
              {host.startsWith("*.") && (
                <small>覆盖 {covered(host)} 个已发现主机</small>
              )}
            </div>
            <Button
              variant="danger"
              onClick={() =>
                edit((v) => {
                  v.playback.cdn_hosts = hosts.filter((h) => h !== host);
                })
              }
            >
              移除
            </Button>
          </div>
        ))}
        <div className="actions">
          <input
            placeholder="cdn.example.org 或 *.example.org"
            aria-label="CDN 主机或通配符"
            value={input}
            onChange={(e) => I(e.target.value)}
          />
          <Button disabled={!input.trim()} job={() => approve(input)}>
            验证并添加
          </Button>
          {!hosts.includes(commonRule) && (
            <Button variant="outline" job={() => approve(commonRule)}>
              批准全部 115 CDN 子域名
            </Button>
          )}
        </div>
      </Panel>
      <Panel title="待审核">
        {pending.length === 0 && <p>暂无新域名</p>}
        {pending.map((h) => (
          <div className="check" key={h.host}>
            <div>
              {h.host}
              <small>
                {when(h.seen)}　{h.sources || "来源未知"}
              </small>
            </div>
            <div className="actions">
              <Button
                variant="ghost"
                job={async () => {
                  await api("host", { host: h.host, forget: true });
                  refresh();
                }}
              >
                忽略
              </Button>
              <Button job={() => approve(h.host)}>验证并批准</Button>
            </div>
          </div>
        ))}
      </Panel>
    </>
  );
}

/** 草稿只在显式保存后提交，后端以配置版本拒绝并发覆盖。 */
export function Manage({ page, snap, stats, update, refresh }: Props) {
  const [c, C] = useState(snap.config),
    [path, P] = useState(""),
    [preview, V] = useState(""),
    [saved, S] = useState(""),
    [dirty, D] = useState(false);
  const edit = (fn: (c: Config) => void) => {
    const v = structuredClone(c);
    fn(v);
    C(v);
    D(true);
    V("");
    S("");
  };
  const number = (
    label: string,
    v: number,
    set: (c: Config, n: number) => void,
  ) => (
    <Field
      type="number"
      label={label}
      value={v}
      set={(s) => edit((d) => set(d, Number(s)))}
    />
  );
  const save = async () => {
    const next = await api<Snapshot>("config", {
      config: c,
      revision: snap.revision,
    });
    update(next);
    C(next.config);
    D(false);
    S("保存成功");
    refresh();
    notify("已备份并保存配置");
  };
  const restart =
    snap.ports[0] !== snap.config.server.proxy_port ||
    snap.ports[1] !== snap.config.server.admin_port;
  return (
    <>
      {snap.permissions.error && (
        <p role="alert">
          {messages[snap.permissions.error]}　UID {snap.permissions.uid} / GID{" "}
          {snap.permissions.gid}。修复后可直接重试保存。
        </p>
      )}
      {page === "maps" && (
        <>
          {c.mappings.map((m, i) => (
            <Panel
              key={i}
              title={"映射 " + (i + 1)}
              action={
                <Button
                  variant="ghost"
                  disabled={c.mappings.length === 1}
                  onClick={() => edit((v) => v.mappings.splice(i, 1))}
                >
                  <Trash2 />
                  删除
                </Button>
              }
            >
              <div className="actions left">
                <Toggle
                  label="启用映射"
                  on={m.enabled}
                  set={(b) => edit((v) => (v.mappings[i].enabled = b))}
                />
                <Toggle
                  label="启用本地来源"
                  on={m.local_enabled}
                  set={(b) => edit((v) => (v.mappings[i].local_enabled = b))}
                />
              </div>
              <div className="fields">
                {(
                  [
                    ["name", "名称"],
                    ["nas_local_dir", "NAS 本地目录"],
                    ["mount_115_dir", "115 挂载目录"],
                    ["remote_115_dir", "115 实际目录"],
                  ] as const
                ).map(([k, l]) => (
                  <Field
                    key={k}
                    label={l}
                    value={m[k]}
                    set={(s) => edit((v) => (v.mappings[i][k] = s))}
                  />
                ))}
              </div>
              <Button
                variant="outline"
                disabled={dirty || !m.enabled}
                job={async () => {
                  await api("probe", {
                    action: "directory",
                    query: m.remote_115_dir,
                  });
                  notify("115 目标目录存在");
                }}
              >
                验证已保存的网盘目录
              </Button>
            </Panel>
          ))}
          <Button
            variant="outline"
            onClick={() =>
              edit((v) =>
                v.mappings.push({
                  name: "新映射",
                  enabled: true,
                  local_enabled: false,
                  nas_local_dir: null,
                  mount_115_dir: "",
                  remote_115_dir: "",
                }),
              )
            }
          >
            <Plus />
            新增映射
          </Button>
          <Panel title="路径预览">
            <Field
              label="极音乐返回的完整文件路径"
              value={path}
              set={(v) => {
                P(v);
                V("");
              }}
            />
            <div className="actions">
              <strong>{preview}</strong>
              <Button
                job={async () =>
                  V((await api("preview", { path, config: c })).path)
                }
              >
                预览转换
              </Button>
            </div>
          </Panel>
        </>
      )}
      {page === "connections" && (
        <>
          <Checks stats={stats} refresh={refresh} />
          <Panel title="定期检测">
            <Toggle
              label="自动检测三项服务"
              on={c.check_enabled}
              set={(b) => edit((v) => (v.check_enabled = b))}
            />
            {number(
              "间隔（5 至 1440 分钟）",
              c.check_minutes,
              (v, n) => (v.check_minutes = n),
            )}
            <p>保存后定时检测，关闭页面后仍会运行。检测不下载音频。</p>
          </Panel>
          <Panel title="连接设置">
            <p>
              为保护凭据，网页允许修改端口与升级至
              HTTPS。更换主机地址或令牌路径请在 NAS 修改 YAML 后重启。
            </p>
            <div className="fields">
              <Field
                label="极音乐地址"
                value={c.server.upstream}
                set={(s) => edit((v) => (v.server.upstream = s))}
              />
              <Field
                label="TgtoDrive 地址"
                value={c.tgtodrive.base_url}
                set={(s) => edit((v) => (v.tgtodrive.base_url = s))}
              />
              <Field
                label="Cookie 响应字段"
                value={c.tgtodrive.cookie_field}
                set={(s) => edit((v) => (v.tgtodrive.cookie_field = s))}
              />
              <Field
                label={
                  snap.token_present ? "令牌文件　已挂载" : "令牌文件　未找到"
                }
                value={c.tgtodrive.token_file}
                readOnly
              />
            </div>
          </Panel>
        </>
      )}
      {page === "hosts" && <Hosts {...{ c, edit, stats, refresh }} />}
      {page === "cache" && (
        <>
          <Panel title="缓存策略">
            <p>
              文件有效期为 0
              时暂停全部缓存。变更策略会清空旧索引，不保存签名直链。
            </p>
            <div className="fields">
              {number(
                "文件有效期（秒）",
                c.cache.file_id_ttl_seconds,
                (v, n) => (v.cache.file_id_ttl_seconds = n),
              )}
              {number(
                "目录有效期（秒）",
                c.cache.directory_ttl_seconds,
                (v, n) => (v.cache.directory_ttl_seconds = n),
              )}
            </div>
            <Button
              variant="outline"
              onClick={() =>
                edit(
                  (v) =>
                    (v.cache.file_id_ttl_seconds = c.cache.file_id_ttl_seconds
                      ? 0
                      : 86400),
                )
              }
            >
              {c.cache.file_id_ttl_seconds ? "暂停缓存" : "启用 24 小时缓存"}
            </Button>
          </Panel>
          <Panel
            title="近 24 小时定位查询"
            action={<a href="#diagnose">单曲对照测速</a>}
          >
            {(["目录", "文件"] as const).map((label, i) => {
              const n = stats.hourly.reduce(
                (sum, h) => sum + (i ? h.attempts : h.dirQueries),
                0,
              );
              const hit = stats.hourly.reduce(
                (sum, h) => sum + ((i ? h.hits : h.dirHits) || 0),
                0,
              );
              return (
                <div className="check" key={label}>
                  <strong>{label}缓存</strong>
                  <span>
                    {n
                      ? hit +
                        " 次命中 / " +
                        n +
                        " 次查询　" +
                        ((hit * 100) / n).toFixed(1) +
                        "%"
                      : "暂无样本"}
                  </span>
                </div>
              );
            })}
            <p>
              音流在本地重播时可能不请求网关。同目录不同曲目可仅命中目录，文件命中时无需逐级查询目录。
            </p>
          </Panel>
          <Cache {...{ stats, refresh }} />
        </>
      )}
      {page === "settings" && (
        <>
          <Panel title="基础设置">
            <div className="fields">
              {number(
                "播放端口",
                c.server.proxy_port,
                (v, n) => (v.server.proxy_port = n),
              )}
              {number(
                "管理端口",
                c.server.admin_port,
                (v, n) => (v.server.admin_port = n),
              )}
              {number(
                "请求超时（秒）",
                c.server.timeout_seconds,
                (v, n) => (v.server.timeout_seconds = n),
              )}
              {number("日志保留（天）", c.log_days, (v, n) => (v.log_days = n))}
              {number(
                "播放并发数",
                c.playback.concurrency,
                (v, n) => (v.playback.concurrency = n),
              )}
              {number(
                "播放排队上限",
                c.playback.queue_size,
                (v, n) => (v.playback.queue_size = n),
              )}
              {number(
                "播放排队超时（毫秒）",
                c.playback.queue_timeout_ms,
                (v, n) => (v.playback.queue_timeout_ms = n),
              )}
            </div>
            <p>
              播放与下载共享 1 至 8 个处理位置，可排队 0 至 64 个请求，等待 100
              至 10000
              毫秒。扫描时若经常排队超时，建议先延长等待时间。提高并发可能触发
              115 限流。
            </p>
            <Toggle
              label="记录曲名、歌手、专辑及文件名"
              on={c.log_titles}
              set={(b) => edit((v) => (v.log_titles = b))}
            />
            <p>
              端口变更需要重启。日志默认只存匿名曲目标识。关闭后隐藏历史曲目信息，不删除旧日志。开启时可展示近期小封面。
            </p>
          </Panel>
          <Panel title="原文件整理">
            <Toggle
              label="启用 115 正式同步"
              on={c.sync_115}
              set={(b) => edit((v) => (v.sync_115 = b))}
            />
            <p>
              保存后立即生效。开启后，正式写入 NAS 会同步至
              115，并允许恢复和清理云端备份。关闭后停止后续云端写入，已开始的切换会先完成或回退。
            </p>
          </Panel>
          <Panel title="播放策略">
            <p>
              仅跳转到经过校验的 115 原文件。忽略转码偏好，禁止 NAS
              中转或转码。每次重新鉴权和签发直链。
            </p>
          </Panel>
          <AccountSettings
            snap={snap}
            update={(account) => update({ ...snap, account })}
          />
          <Password />
          <Panel title="关于极音乐助手">
            <p>
              运行身份 UID {snap.permissions.uid} / GID {snap.permissions.gid}
              {"　"}
              ZMusic-302 v{snap.version}　播放端口 {snap.ports[0]}　管理端口{" "}
              {snap.ports[1]}
            </p>
            <a
              href="https://github.com/jaybinler/Zmusic302"
              target="_blank"
              rel="noreferrer"
            >
              GitHub 项目 ↗
            </a>
          </Panel>
        </>
      )}
      <section className="save row">
        <span>
          {dirty
            ? "未保存，切换页面会放弃修改"
            : restart
              ? "重启容器后新端口生效"
              : saved || "配置已同步"}
        </span>
        <Button disabled={!dirty} job={save}>
          <Save />
          保存配置
        </Button>
      </section>
    </>
  );
}

function Password() {
  const [password, P] = useState(""),
    [change, C] = useState("");
  return (
    <Panel title="管理员安全">
      <div className="fields">
        <Field type="password" label="当前密码" value={password} set={P} />
        <Field
          type="password"
          label="新密码（至少 12 位）"
          value={change}
          set={C}
        />
      </div>
      <Button
        variant="outline"
        job={async () => {
          const r = await api("password", {
            user: sessionStorage.user,
            password,
            change,
          });
          sessionStorage.token = r.token;
          P("");
          C("");
          notify("密码已更改，旧会话已注销");
        }}
      >
        修改密码
      </Button>
    </Panel>
  );
}
