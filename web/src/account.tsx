import { useCallback, useState } from "react";
import { api, type Snapshot } from "./api";
import { Button, Panel, Field, Toggle, notify } from "./ui";

type Account = Snapshot["account"];

/** 对已保存账号只发送版本引用，临时账号不回写设置。 */
export function useMusicAccount(account: Account, diagnostic = false) {
  const [temporary, setTemporary] = useState(false);
  const [user, setUser] = useState("");
  const [password, setPassword] = useState("");
  const available = account.state === "ready";
  const saved = available && !temporary;
  const fields = (
    <>
      {available && (
        <div className="lib-bar">
          <span>
            {saved
              ? "使用 NAS 已保存的极音乐账号"
              : "本次使用临时账号，不覆盖已保存账号"}
          </span>
          <Button
            variant="outline"
            onClick={() => {
              setTemporary(!temporary);
              setUser("");
              setPassword("");
            }}
          >
            {saved ? "临时使用其他账号" : "改用已保存账号"}
          </Button>
        </div>
      )}
      {!available && (
        <p>
          {account.state === "broken"
            ? "已保存的凭据无法读取，请重新配置。"
            : "可在系统设置中加密保存账号，免去重复输入。"}{" "}
          <a href="#settings">前往系统设置</a>
        </p>
      )}
      {!saved && (
        <div className="fields">
          <Field label="极音乐账号" value={user} set={setUser} />
          <Field
            label={diagnostic ? "极音乐密码" : "极音乐密码（仅本次任务）"}
            type="password"
            value={password}
            set={setPassword}
          />
        </div>
      )}
    </>
  );
  return {
    fields,
    auth: saved ? { saved: account.version } : { user, password },
    ready: saved || (!!user.trim() && !!password),
    clearPassword: useCallback(() => setPassword(""), []),
  };
}

/** 凭据单独提交，避免普通配置保存把密码写入 YAML 或历史备份。 */
export function AccountSettings({
  snap,
  update,
}: {
  snap: Snapshot;
  update: (account: Account) => void;
}) {
  const { account, revision } = snap;
  const saved = account.state === "ready";
  const broken = account.state === "broken";
  const [user, U] = useState("");
  const [password, P] = useState("");
  const [remember, R] = useState(saved);
  const [busy, B] = useState(false);
  const [tested, T] = useState(false);
  const complete = !!user.trim() && !!password;
  const testSaved = saved && !user && !password;
  async function submit(action: "save" | "clear" | "test") {
    if (
      action === "clear" &&
      !confirm("清除 NAS 上的极音乐账号和加密密钥？已启动的任务不会停止。")
    )
      return;
    if (
      action === "save" &&
      saved &&
      !confirm("替换 NAS 上已保存的极音乐账号？现有资料库分区将保留。")
    )
      return;
    T(false);
    B(true);
    try {
      const payload =
        action === "clear"
          ? {}
          : action === "test" && testSaved
            ? { saved: account.version }
            : { user, password };
      const result = await api("music-account", {
        action,
        revision,
        version: account.version,
        ...payload,
      });
      if (action === "test") {
        T(true);
        return;
      }
      update(result);
      U("");
      P("");
      R(result.state === "ready");
      notify(action === "clear" ? "已清除极音乐凭据" : "极音乐账号已加密保存");
    } finally {
      B(false);
    }
  }
  return (
    <Panel title="极音乐账号">
      <p>
        {saved
          ? "已加密保存。留空可测试已保存账号，填写完整账号和密码可替换。"
          : broken
            ? "凭据无法解密，请检查服务地址和密钥，或清除后重新保存。"
            : "尚未保存。请填写极音乐媒体库账号，与后台管理员账号分开。"}
      </p>
      <p>
        保存后，扫描、重试和单曲诊断将默认使用此账号。密钥和密文均位于 NAS
        数据目录，请限制访问。本项单独保存。
      </p>
      <fieldset
        disabled={busy}
        style={{ border: 0, padding: 0, margin: 0, minWidth: 0 }}
      >
        <div className="fields">
          <Field
            label="极音乐用户名"
            value={user}
            set={(v) => {
              U(v);
              T(false);
            }}
          />
          <Field
            label="极音乐密码"
            type="password"
            value={password}
            set={(v) => {
              P(v);
              T(false);
            }}
          />
        </div>
        <Toggle label="记住登录凭据（在 NAS 加密保存）" on={remember} set={R} />
        <div className="actions">
          <Button
            variant="outline"
            disabled={!complete && !testSaved}
            job={() => submit("test")}
          >
            测试连接
          </Button>
          <Button
            disabled={!complete || !remember || broken}
            job={() => submit("save")}
          >
            加密保存账号
          </Button>
          {account.state !== "empty" && (
            <Button variant="danger" job={() => submit("clear")}>
              清除凭据
            </Button>
          )}
        </div>
      </fieldset>
      {tested && <p role="status">极音乐连接测试通过</p>}
      {saved && !remember && (
        <p>
          取消勾选只会阻止保存新凭据。如需删除已保存账号，请点击「清除凭据」。
        </p>
      )}
    </Panel>
  );
}
