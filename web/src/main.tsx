import { useState, useEffect, useRef } from "react";
import { createRoot } from "react-dom/client";
import {
  LibraryBig,
  LayoutDashboard,
  FolderSync,
  ScanSearch,
  Database,
  Cable,
  Globe2,
  ScrollText,
  Settings2,
  LogOut,
  Menu,
  Sun,
  Moon,
  Monitor,
  ArrowRight,
  AudioLines,
  RefreshCw,
} from "lucide-react";
import { api, type Snapshot, type Stats } from "./api";
import { Button, Logo, Field, notify } from "./ui";
import { Dashboard, Logs, useChanges, Alerts } from "./monitor";
import { Manage, Diagnostic } from "./manage";
import { Library } from "./library";
import "./style.css";

const nav = [
  ["home", "运行概览", LayoutDashboard],
  ["library", "音乐资料库", LibraryBig],
  ["maps", "目录映射", FolderSync],
  ["diagnose", "单曲诊断", ScanSearch],
  ["cache", "文件缓存", Database],
  ["connections", "服务连接", Cable],
  ["hosts", "CDN 域名", Globe2],
  ["logs", "运行日志", ScrollText],
  ["settings", "系统设置", Settings2],
] as const;
function Access({ setup, done }: { setup: boolean; done: () => void }) {
  const [user, U] = useState("admin"),
    [password, P] = useState(""),
    [code, C] = useState(""),
    [err, E] = useState(""),
    [busy, B] = useState(false);
  async function submit() {
    if (busy) return;
    B(true);
    E("");
    try {
      const d = await api("login", { user, password, code });
      sessionStorage.token = d.token;
      sessionStorage.user = d.user;
      done();
    } catch (e) {
      E((e as Error).message);
    } finally {
      B(false);
    }
  }
  return (
    <main className="access">
      <div className="gate">
        <aside>
          <Logo />
          <div className="vinyl">
            <i>
              <AudioLines />
            </i>
          </div>
          <footer>
            极音乐助手 <span>v0.4.34.1</span>
          </footer>
        </aside>
        <form
          onSubmit={(e) => {
            e.preventDefault();
            void submit();
          }}
        >
          <Logo />
          <h1>{setup ? "创建管理员账号" : "登录管理后台"}</h1>
          {setup && <p>一次性初始化码位于 NAS 的 data/bootstrap.txt。</p>}
          {setup && (
            <Field type="password" label="初始化码" value={code} set={C} />
          )}
          <Field label="管理员账号" value={user} set={U} />
          <Field
            label={setup ? "管理密码（至少 12 位）" : "管理密码"}
            type="password"
            value={password}
            set={P}
          />
          {err && <div role="alert">{err}</div>}
          <Button
            type="submit"
            disabled={busy || !user || !password || (setup && !code)}
          >
            {setup ? "创建并进入" : "登录"}
            <ArrowRight />
          </Button>
        </form>
      </div>
    </main>
  );
}

function uptime(seconds: number) {
  const minutes = Math.max(0, Math.floor(seconds / 60));
  return [
    minutes >= 1440 && Math.floor(minutes / 1440) + " 天",
    minutes >= 60 && Math.floor((minutes % 1440) / 60) + " 小时",
    (minutes % 60) + " 分钟",
  ]
    .filter(Boolean)
    .join(" ");
}
function Console({ logout }: { logout: () => void }) {
  const [snap, S] = useState<Snapshot>(),
    [stats, T] = useState<Stats>(),
    [page, N] = useState(location.hash.slice(1) || "home"),
    [open, O] = useState(false),
    [theme, H] = useState(localStorage.theme || "system"),
    [error, E] = useState("");
  const tick = useChanges();
  const [windowHours, setHours] = useState(24);
  const range = page === "home" ? windowHours : 24;
  const seq = useRef(0);
  const activeRange = useRef(range);
  activeRange.current = range;
  const [seed, setSeed] = useState<string>();
  const openDiagnostic = (title: string) => {
    setSeed(title);
    location.hash = "diagnose";
  };
  const current = nav.find((n) => n[0] === page) || nav[0];
  const refresh = async () => {
    if (range !== activeRange.current) return;
    const n = ++seq.current;
    try {
      const result = await api<Stats>("stats?hours=" + range);
      if (n === seq.current) T(result);
    } catch (e) {
      notify(String(e));
    }
  };
  const init = () =>
    api<Snapshot>("config")
      .then(S)
      .catch((e) => E(e.message));
  useEffect(() => {
    void init();
    const change = () => {
      notify("");
      if (location.hash !== "#diagnose") setSeed(undefined);
      N(location.hash.slice(1));
      O(false);
      window.scrollTo(0, 0);
    };
    window.addEventListener("hashchange", change);

    return () => {
      window.removeEventListener("hashchange", change);
    };
  }, []);
  useEffect(() => {
    void refresh();
    const timer = setInterval(refresh, 60000);
    return () => clearInterval(timer);
  }, [tick, range]);
  useEffect(() => {
    localStorage.theme = theme;
    applyTheme(theme);
  }, [theme]);
  const Theme = theme === "dark" ? Moon : theme === "light" ? Sun : Monitor;
  if (!snap || !stats)
    return (
      <main className="access">
        <div>
          {error || "正在连接极音乐助手…"}{" "}
          <Button onClick={() => location.reload()}>重试</Button>
        </div>
      </main>
    );

  return (
    <div className="shell">
      {open && <div className="veil" onClick={() => O(false)} />}
      <nav className={open ? "open" : ""}>
        <Logo />
        {nav.map(([id, title, Icon], i) => (
          <div key={id}>
            {[1, 5, 7].includes(i) && (
              <small>
                {i === 1 ? "音乐管理" : i === 5 ? "连接管理" : "系统"}
              </small>
            )}
            <a
              href={"#" + id}
              className={current[0] === id ? "active" : ""}
              onClick={() => O(false)}
            >
              <Icon />
              {title}
            </a>
          </div>
        ))}
        <footer>
          <span>极音乐助手</span>
          <code>v{snap.version}</code>
        </footer>
      </nav>
      <div className="work">
        <header>
          <button
            className="mobile"
            aria-label="打开菜单"
            onClick={() => O(true)}
          >
            <Menu />
          </button>
          <span className="online">网关在线</span>
          <span className="elapsed">
            运行 {uptime(stats.now - snap.started)}　端口 {snap.ports[0]}
          </span>
          <div className="tools">
            <button
              title="切换主题"
              aria-label="切换主题"
              onClick={() =>
                H(
                  theme === "system"
                    ? "dark"
                    : theme === "dark"
                      ? "light"
                      : "system",
                )
              }
            >
              <Theme />
            </button>
            <span>{sessionStorage.user}</span>
            <button
              title="退出登录"
              aria-label="退出登录"
              onClick={async () => {
                try {
                  await api("logout", {});
                } finally {
                  logout();
                }
              }}
            >
              <LogOut />
            </button>
          </div>
        </header>
        <main>
          <div className="row title">
            <h1>{current[1]}</h1>
            {current[0] === "home" && (
              <div className="range">
                <select
                  aria-label="统计范围"
                  value={windowHours}
                  onChange={(e) => setHours(Number(e.target.value))}
                >
                  {[6, 24, 72].map((n) => (
                    <option key={n} value={n}>
                      最近 {n} 小时
                    </option>
                  ))}
                </select>
                <Button aria-label="刷新统计" variant="outline" job={refresh}>
                  <RefreshCw />
                </Button>
              </div>
            )}
          </div>
          <Alerts stats={stats} />
          {(page === "logs" || (page === "diagnose" && seed !== undefined)) && (
            <div className="logview" hidden={page !== "logs"}>
              <Logs tick={tick} stats={stats} openDiagnostic={openDiagnostic} />
            </div>
          )}
          {current[0] === "home" ? (
            <Dashboard {...{ stats, tick, refresh }} />
          ) : current[0] === "library" ? (
            <Library account={snap.account} passive={snap.config.log_titles} />
          ) : current[0] === "logs" ? null : current[0] === "diagnose" ? (
            <Diagnostic account={snap.account} refresh={refresh} seed={seed} />
          ) : (
            <Manage
              key={current[0]}
              page={current[0]}
              {...{ stats, snap, refresh }}
              update={S}
            />
          )}
        </main>
      </div>
    </div>
  );
}

function App() {
  const [mode, M] = useState("loading"),
    [msg, F] = useState("");
  useEffect(() => {
    let timer = 0;
    const out = () => {
      sessionStorage.clear();
      M("login");
    };
    const show = (e: Event) => {
      F((e as CustomEvent).detail);
      clearTimeout(timer);
      timer = window.setTimeout(() => F(""), 5000);
    };
    window.addEventListener("expired", out);
    window.addEventListener("notice", show);
    api("session")
      .then((v) => M(v.setup ? "setup" : v.authenticated ? "console" : "login"))
      .catch((e) => M(e.message));
    return () => {
      window.removeEventListener("notice", show);
      window.removeEventListener("expired", out);
      clearTimeout(timer);
    };
  }, []);
  return (
    <>
      {mode === "console" ? (
        <Console logout={() => window.dispatchEvent(new Event("expired"))} />
      ) : ["login", "setup"].includes(mode) ? (
        <Access setup={mode === "setup"} done={() => M("console")} />
      ) : (
        <main className="access">{mode === "loading" ? "连接中…" : mode}</main>
      )}
      {msg && (
        <div className="toast" role="status">
          {msg}
        </div>
      )}
    </>
  );
}
const systemDark = window.matchMedia("(prefers-color-scheme: dark)");
function applyTheme(theme: string) {
  const dark = theme === "dark" || (theme === "system" && systemDark.matches);
  document.documentElement.classList.toggle("dark", dark);
  document.documentElement.dataset.theme = theme;
}
function syncTheme() {
  applyTheme(localStorage.theme || "system");
}
systemDark.addEventListener("change", syncTheme);
syncTheme();
createRoot(document.getElementById("root")!).render(<App />);
