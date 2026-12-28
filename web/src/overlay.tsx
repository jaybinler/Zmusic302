import { useEffect, useState } from "react";
import { api } from "./api";
import { Button, Panel, Toggle, notify } from "./ui";

const names: Record<string, string> = {
  title: "曲名",
  artist: "歌手",
  album: "专辑",
  albumArtist: "专辑艺术家",
  year: "年份",
  track: "轨号",
  discNumber: "碟号",
  coverArt: "封面",
  lyrics: "歌词",
};
type Data = { flags: Record<string, boolean>; stats: Record<string, number> };
export type Comparison = {
  matched: boolean;
  enabled: boolean;
  rows: [string, string | number, string | number, string | number][];
};

/** 仅修改当前账号分区的播放器输出，不改变资料库原值。 */
export function PlayerSettings({ scope }: { scope: string }) {
  const [data, setData] = useState<Data>();
  const [draft, set] = useState<Data["flags"]>();
  const [error, fail] = useState("");
  const [saving, busy] = useState(false);
  useEffect(() => {
    const abort = new AbortController();
    api<Data>("overlay", { scope }, abort.signal)
      .then((r) => {
        if (!abort.signal.aborted) {
          setData(r);
          set(r.flags);
        }
      })
      .catch((e) => {
        if (!abort.signal.aborted) fail(String(e));
      });
    return () => abort.abort();
  }, [scope]);
  if (!data || !draft) return <p role="status">{error || "读取接管设置…"}</p>;
  const s = data.stats;
  return (
    <section>
      <h3>播放器元数据接管</h3>
      <Toggle
        label="启用本库接管"
        on={draft.enabled}
        set={(v) => set({ ...draft, enabled: v })}
      />
      <p>
        仅影响通过助手连接的播放器。已确认的修正优先，自动补全只填补缺失资料。保存后请刷新播放器曲库。
      </p>
      <fieldset disabled={!draft.enabled || saving} className="lib-bar">
        {Object.entries(names).map(([k, label]) => (
          <label key={k}>
            <input
              type="checkbox"
              checked={draft[k]}
              onChange={(e) => set({ ...draft, [k]: e.target.checked })}
            />{" "}
            {label}
          </label>
        ))}
      </fieldset>
      <div className="lib-bar">
        <Button
          disabled={
            saving ||
            Object.keys(draft).every((k) => draft[k] === data.flags[k])
          }
          job={async () => {
            busy(true);
            try {
              const r = await api<Data>("overlay", {
                action: "save",
                scope,
                flags: draft,
              });
              setData(r);
              notify("播放器接管设置已保存");
            } finally {
              busy(false);
            }
          }}
        >
          保存接管设置
        </Button>
        <Button
          variant="outline"
          disabled={saving}
          job={async () => {
            const r = await api<Data>("overlay", { scope });
            setData((prev) => prev && { ...prev, stats: r.stats });
          }}
        >
          刷新接管统计
        </Button>
        <a href="#diagnose">单曲诊断</a>
      </div>
      <p>
        本次运行　请求 {s.requests || 0} 次　修正曲目 {s.songs || 0}{" "}
        次　封面命中 {s.covers || 0} 次　歌词命中 {s.lyrics || 0} 次（同步{" "}
        {s.synced || 0} 次）
      </p>
      <p>
        回退 {s.fallbacks || 0} 次　异常 {s.errors || 0} 次　平均接管耗时{" "}
        {((s.micros || 0) / 1000 / (s.requests || 1)).toFixed(1)} ms
      </p>
    </section>
  );
}

/** 只显示经管理端脱敏的字段差异与资源类型。 */
export function PlayerComparison({ data }: { data: Comparison }) {
  return (
    <Panel title="播放器最终返回">
      <p>
        {!data.enabled
          ? "此账号已关闭接管。"
          : data.matched
            ? "已匹配当前账号资料库。"
            : "未匹配到身份有效的曲目，保留上游结果。"}
      </p>
      <div className="overflow-x-auto">
        <table>
          <thead>
            <tr>
              {["字段", "极音乐", "资料库", "播放器最终值"].map((k) => (
                <th key={k}>{k}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {data.rows.map(([k, old, value, now]) => (
              <tr key={k}>
                <td>{names[k]}</td>
                <td>{old || "—"}</td>
                <td>{value || "—"}</td>
                <td>
                  {old === now ? now || "—" : <strong>{now || "—"}</strong>}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </Panel>
  );
}
