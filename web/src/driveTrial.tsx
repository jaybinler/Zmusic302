import { useState } from "react";
import { api, headers } from "./api";
import { Button } from "./ui";

type Result = {
  message: string;
  ticket?: string;
  renamed?: boolean;
  restored?: boolean;
};
const targets = { file: "文件", folder: "文件夹" };

/** 只在显式点击时连接 115。一次预检只允许一个对象往返改名。 */
export function DriveTrial() {
  const [ticket, setTicket] = useState("");
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [confirmed, confirm] = useState(false);
  const [results, save] = useState<
    Partial<Record<keyof typeof targets, Result>>
  >({});
  async function sample() {
    setBusy(true);
    try {
      const response = await fetch("/api/drive-trial/sample", {
        headers: headers(),
      });
      if (!response.ok) throw Error();
      const a = document.createElement("a");
      a.href = URL.createObjectURL(await response.blob());
      a.download = "ZMusic302-Test.mp3";
      a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 30000);
    } catch {
      setMessage("样本下载失败，请检查管理会话。");
    } finally {
      setBusy(false);
    }
  }
  async function run(action: "check" | keyof typeof targets) {
    setBusy(true);
    setTicket("");
    confirm(false);
    setMessage(
      action === "check"
        ? "正在只读预检…"
        : "正在改名、回读并恢复，请勿操作测试目录或关闭页面。",
    );
    try {
      const result = await api<Result>("drive-trial", {
        action,
        ticket: action === "check" ? "" : ticket,
      });
      if (action === "check") {
        setTicket(result.ticket ?? "");
        setMessage(result.message);
      } else {
        save((prev) => ({ ...prev, [action]: result }));
        setMessage(
          result.restored
            ? "本次验证结束。验证另一项前请重新预检。"
            : "请先核对云端实际名称。",
        );
      }
    } catch (e) {
      const message = e instanceof Error ? e.message : "请求失败";
      setMessage(message);
      if (action !== "check")
        save((prev) => ({
          ...prev,
          [action]: {
            message: message + "。请核对 115 实际名称，勿直接重试。",
          },
        }));
    } finally {
      setBusy(false);
    }
  }
  return (
    <details className="write-change">
      <summary>115 云端写入验证 · 仅限静音样本</summary>
      <p>
        使用服务连接中的 TgtoDrive 账号。在 115 根目录新建
        ZMusic302-WriteTest，里面只放下方下载的
        ZMusic302-Test.mp3。不要使用正式音乐或共享目录。
      </p>
      <p>
        临时名称为 ZMusic302-文件验证.mp3 和
        ZMusic302-目录验证。每次只改一项，随后恢复原名。中断后请在 115
        核对并手动复原。
      </p>
      <div className="actions">
        <Button variant="outline" disabled={busy} onClick={() => void sample()}>
          下载静音样本
        </Button>
        <Button
          variant="outline"
          disabled={busy}
          onClick={() => void run("check")}
        >
          115 只读预检
        </Button>
      </div>
      <p role="status">{message}</p>
      {ticket && (
        <label>
          <input
            type="checkbox"
            checked={confirmed}
            onChange={(e) => confirm(e.target.checked)}
          />
          确认只对上述测试对象执行临时改名和恢复，预检五分钟内有效
        </label>
      )}
      <p>本页最近一次结果（刷新后清除）</p>
      {(Object.keys(targets) as (keyof typeof targets)[]).map((key) => {
        const result = results[key];
        return (
          <div key={key}>
            <Button
              variant="outline"
              disabled={busy || !ticket || !confirmed}
              onClick={() => void run(key)}
            >
              验证{targets[key]}改名
            </Button>{" "}
            <strong>
              {!result
                ? "未测试"
                : result.restored
                  ? "已改名并恢复"
                  : result.renamed
                    ? "改名成功，恢复未确认"
                    : "未确认"}
            </strong>{" "}
            {result?.message}
          </div>
        );
      })}
      <p>
        <strong>音乐内部标签 · 未实测</strong>　当前接入未找到直接写入 ID3
        的接口。改名不验证音频内容写入能力，本试验不上传、覆盖或删除文件。
      </p>
    </details>
  );
}
