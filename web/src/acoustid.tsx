import { useEffect, useRef, useState } from "react";
import {
  CheckCircle2,
  Copy,
  ExternalLink,
  Eye,
  EyeOff,
  AlertCircle,
} from "lucide-react";
import { api, messages } from "./api";
import { Button } from "./ui";
import "./acoustid.css";

type Auth = {
  version: string;
  state: "ready" | "empty" | "broken";
  enabled: boolean;
  tool: boolean;
  code?: string;
  expires?: string;
  approval?: string;
};
type Action =
  | "status"
  | "link"
  | "save_check"
  | "check"
  | "enable"
  | "disable"
  | "disconnect";
const register = "https://acoustid.org/new-application";
const personal = "https://acoustid.org/api-key";

function OfficialLink({ href, children }: { href: string; children: string }) {
  return (
    <a href={href} target="_blank" rel="noopener noreferrer">
      {children}
      <ExternalLink aria-hidden />
    </a>
  );
}

function Secret({
  kind,
  value,
  onChange,
  disabled,
}: {
  kind: "应用" | "用户";
  value: string;
  onChange: (s: string) => void;
  disabled: boolean;
}) {
  const [reveal, show] = useState(false);
  const name = kind + "密钥";
  const app = kind === "应用";
  return (
    <div className="ac-field">
      <div className="ac-label">
        <label htmlFor={"ac-" + kind}>{name}</label>
        <OfficialLink href={app ? register : personal}>
          {"获取" + name}
        </OfficialLink>
      </div>
      <div className="ac-input">
        <input
          id={"ac-" + kind}
          disabled={disabled}
          aria-label={"AcoustID " + name}
          type={reveal ? "text" : "password"}
          value={value}
          onChange={(e) => onChange(e.target.value)}
          maxLength={256}
          autoComplete="new-password"
          autoCapitalize="none"
          spellCheck={false}
          placeholder={
            app ? "从注册后的应用详情页复制" : "从个人 API Key 页面复制"
          }
        />
        <button
          type="button"
          aria-label={(reveal ? "隐藏" : "显示") + name}
          onClick={() => show(!reveal)}
        >
          {reveal ? <EyeOff /> : <Eye />}
        </button>
      </div>
    </div>
  );
}

function ShortCode({ code, expires }: { code: string; expires: string }) {
  const [now, tick] = useState(Date.now),
    [hint, H] = useState("复制短码");
  useEffect(() => {
    const id = setInterval(() => tick(Date.now()), 1000);
    return () => clearInterval(id);
  }, []);
  const left = Math.max(0, Math.ceil((Date.parse(expires) - now) / 1000));
  async function copy() {
    try {
      await navigator.clipboard.writeText(code);
      H("已复制");
    } catch {
      H("请手动复制短码");
    }
  }
  return (
    <div className="ac-code">
      <div className="ac-row">
        <strong>{code}</strong>
        <Button variant="outline" onClick={copy}>
          <Copy />
          {hint}
        </Button>
        <span>
          剩余 {Math.floor(left / 60)} 分 {left % 60} 秒
        </span>
      </div>
      <p>
        打开{" "}
        <OfficialLink href="https://acoustid.org/link">
          AcoustID 关联页
        </OfficialLink>{" "}
        输入短码并确认。此页会自动检测授权。
      </p>
    </div>
  );
}

function problem(e: unknown) {
  if (e instanceof SyntaxError)
    return "管理服务响应异常，请检查 NAS 或反向代理。";
  if (e instanceof TypeError) return "无法连接管理服务，请检查与 NAS 的连接。";
  return e instanceof Error ? e.message : "操作失败，请重试。";
}

/** 只展示本次输入，切换授权方式时取消旧轮询，已保存的密钥不回显。 */
export function AcoustID() {
  const [auth, set] = useState<Auth>(),
    [mode, switchTo] = useState<"manual" | "link">("manual"),
    [app, A] = useState(""),
    [user, U] = useState(""),
    [error, E] = useState(""),
    [busy, B] = useState(false),
    [open, O] = useState(false);
  const poll = useRef<AbortController | null>(null);
  const manual = mode === "manual",
    ready = auth?.state === "ready";
  const pending = auth?.approval === "pending";
  const issue =
    auth?.approval && !pending && auth.approval !== "approved"
      ? auth.approval === "expired" && auth.expires
        ? "短码已过期。请重新填写应用密钥并生成短码。"
        : messages["acoustid_" + auth.approval]
      : "";
  const status = !auth
    ? "读取中"
    : auth.state === "broken"
      ? "密钥无法读取"
      : !ready
        ? "尚未配置"
        : pending
          ? "等待短码授权"
          : issue
            ? "授权异常"
            : auth.enabled
              ? "已授权并启用"
              : auth.approval === "approved"
                ? "已授权，尚未启用"
                : "已保存，待检测";
  function edit() {
    E("");
    poll.current?.abort();
  }
  function choose(next: typeof mode) {
    if (next === mode) return;
    edit();
    U("");
    switchTo(next);
  }
  async function change(action: Action) {
    if (
      action === "disconnect" &&
      !confirm("清除此设备上的 AcoustID 密钥并停止识别？")
    )
      return;
    const saving = action === "save_check" || action === "link";
    if (
      saving &&
      ready &&
      !confirm(
        "本次操作成功后会替换已保存的密钥，停用 AcoustID 并停止相关验证。确认继续？",
      )
    )
      return;
    if (saving && !/^[!-~]{1,256}$/.test(app.trim())) {
      E(messages.acoustid_app_invalid);
      return;
    }
    if (action === "save_check" && !/^[!-~]{1,256}$/.test(user.trim())) {
      E(messages.acoustid_user_invalid);
      return;
    }
    edit();
    B(true);
    try {
      const next = await api<Auth>("validation", {
        action,
        version: auth?.version,
        ...(saving ? { app_key: app.trim() } : {}),
        ...(action === "save_check" ? { user_key: user.trim() } : {}),
      });
      if (
        auth?.code &&
        auth.expires &&
        Date.parse(auth.expires) > Date.now() &&
        next.version === auth.version &&
        (action === "status" ||
          (action === "check" && next.approval === "pending"))
      )
        set({
          ...next,
          approval: "pending",
          code: auth.code,
          expires: auth.expires,
        });
      else set(next);
      if (saving || action === "disconnect") {
        A("");
        U("");
      }
    } catch (e) {
      E(problem(e));
    } finally {
      B(false);
    }
  }
  useEffect(() => {
    const controller = new AbortController();
    api<Auth>("validation", { action: "status" }, controller.signal)
      .then((a) => {
        if (!controller.signal.aborted) set(a);
      })
      .catch((e) => {
        if (!controller.signal.aborted) E(problem(e));
      });
    return () => controller.abort();
  }, []);
  useEffect(() => {
    if (!auth?.code || !auth.expires || !pending) return;
    const expiry = Date.parse(auth.expires);
    const timer = setTimeout(
      () => {
        poll.current?.abort();
        set((prev) =>
          prev?.code === auth.code && prev?.version === auth.version
            ? { ...prev, code: undefined, approval: "expired" }
            : prev,
        );
      },
      Math.max(0, expiry - Date.now()),
    );
    return () => clearTimeout(timer);
  }, [auth, pending]);
  useEffect(() => {
    if (
      !open ||
      manual ||
      busy ||
      !auth?.code ||
      !auth.expires ||
      !pending ||
      error ||
      app
    )
      return;
    const version = auth.version,
      expiry = Date.parse(auth.expires);
    const controller = new AbortController();
    poll.current = controller;
    let timer: number;
    async function check() {
      if (controller.signal.aborted || Date.now() >= expiry) return;
      try {
        const next = await api<Auth>(
          "validation",
          { action: "check", version },
          controller.signal,
        );
        if (controller.signal.aborted || Date.now() >= expiry) return;
        if (next.approval !== "pending") set(next);
        else timer = window.setTimeout(check, 5000);
      } catch (e) {
        if (!controller.signal.aborted) E(problem(e));
      }
    }
    timer = window.setTimeout(check, 5000);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [auth, open, manual, pending, busy, error, app]);
  const warning =
    error ||
    issue ||
    (auth?.state === "broken" ? "密钥无法读取，请断开关联后重新配置。" : "");
  const locked = busy || !auth || auth.state === "broken";
  return (
    <details
      className="trial ac"
      onToggle={(e) => {
        if (e.target === e.currentTarget) O(e.currentTarget.open);
      }}
    >
      <summary>
        AcoustID · {auth?.enabled ? "已启用" : "已停用"} · 仅限验证
      </summary>
      <div className="ac-head">
        <strong
          role="status"
          className={issue ? "ac-error" : auth?.enabled ? "ac-ok" : ""}
        >
          {auth?.enabled ? <CheckCircle2 /> : <i />}
          {status}
        </strong>
        <div className="ac-row">
          {ready && (
            <>
              <Button
                variant="outline"
                disabled={busy}
                onClick={() => change("check")}
              >
                检测授权
              </Button>
              <Button
                disabled={busy || (!auth.enabled && !!(pending || issue))}
                onClick={() => change(auth.enabled ? "disable" : "enable")}
              >
                {auth.enabled ? "停用 AcoustID" : "启用 AcoustID"}
              </Button>
            </>
          )}
          {auth && auth.state !== "empty" && (
            <Button
              disabled={busy}
              variant="ghost"
              onClick={() => change("disconnect")}
            >
              断开关联
            </Button>
          )}
        </div>
      </div>
      {ready && (
        <p>已保存的密钥不会显示。仅在更换密钥或重新关联时填写下方内容。</p>
      )}
      <div className="ac-form">
        <div>
          <h3>
            <b>1</b>填写应用密钥
          </h3>
          <p>两种方式都需要应用密钥。个人 API Key 仅用于第二步。</p>
          <Secret
            key={"app" + auth?.version}
            kind="应用"
            disabled={locked}
            value={app}
            onChange={(v) => {
              edit();
              A(v);
            }}
          />
          <details className="ac-help">
            <summary>如何注册应用？</summary>
            <p>登录后填写应用信息，提交后从应用详情页复制密钥。</p>
            <dl>
              <dt>名称</dt>
              <dd>ZMusic302</dd>
              <dt>版本</dt>
              <dd>0.4.16</dd>
              <dt>网站</dt>
              <dd>https://github.com/jaybinler/Zmusic302</dd>
            </dl>
          </details>
        </div>
        <div>
          <h3>
            <b>2</b>选择授权方式
          </h3>
          <div className="ac-modes" role="group" aria-label="授权方式">
            <button
              type="button"
              aria-pressed={manual}
              disabled={busy}
              onClick={() => choose("manual")}
            >
              手动填写（推荐）
            </button>
            <button
              type="button"
              aria-pressed={!manual}
              disabled={busy}
              onClick={() => choose("link")}
            >
              短码授权
            </button>
          </div>
          {manual ? (
            <>
              <Secret
                key={"user" + auth?.version}
                kind="用户"
                disabled={locked}
                value={user}
                onChange={(v) => {
                  edit();
                  U(v);
                }}
              />
              <Button
                disabled={locked || !app.trim() || !user.trim()}
                job={() => change("save_check")}
              >
                保存并检测授权
              </Button>
            </>
          ) : (
            <>
              {auth?.code && auth.expires && !app ? (
                <ShortCode
                  key={auth.code}
                  code={auth.code}
                  expires={auth.expires}
                />
              ) : (
                <>
                  <p>
                    无需填写用户密钥。生成短码后，在 AcoustID 网站确认关联。
                  </p>
                  <Button
                    disabled={locked || !app.trim()}
                    job={() => change("link")}
                  >
                    生成短码
                  </Button>
                </>
              )}
            </>
          )}
        </div>
      </div>
      {warning && (
        <div role="alert" className="ac-warning">
          <AlertCircle />
          <span>{warning}</span>
          {error && (
            <Button
              variant="outline"
              disabled={busy}
              onClick={() => change("status")}
            >
              刷新状态
            </Button>
          )}
        </div>
      )}
      <p className="ac-foot">
        授权成功后需单独启用。识别时只发送标识或指纹和完整时长，不上传音频。
        {auth && !auth.tool && " 当前环境缺少 fpcalc，无法计算新指纹。"}
      </p>
    </details>
  );
}
