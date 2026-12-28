export type Coverage = {
  songs: number;
  core: number | null;
  all: number | null;
  coreComplete: number;
  complete: number;
  onlyDisc: number;
  optionalMissing: number;
  states: Record<string, number>;
  combinations: Record<string, number>;
  single: Record<string, number>;
  fields: Record<string, number | null>;
  levels: Record<string, string>;
};

/** 展示当前有效资料，与历史批次的写入率分开计算。 */
export function Completeness({
  data,
  labels,
}: {
  data?: Coverage;
  labels: Record<string, string>;
}) {
  if (!data?.songs) return null;
  const percent = (v: number | null) => (v === null ? "—" : v + "%");
  return (
    <details className="lib-task">
      <summary>
        核心字段完整率 <strong>{percent(data.core)}</strong>　全部字段完整率{" "}
        <strong>{percent(data.all)}</strong>　仅缺碟号 {data.onlyDisc} 首
      </summary>
      <p>
        按当前 {data.songs} 首歌曲的有效字段数计算。核心统计含
        {Object.entries(data.levels)
          .filter(([, level]) => ["核心", "高"].includes(level))
          .map(([k]) => labels[k] || k)
          .join("、")}
        。全部统计含九项。
      </p>
      <p>
        全部补全 {data.complete} 首　仅核心补全完成{" "}
        {data.coreComplete - data.complete} 首　核心未齐{" "}
        {data.songs - data.coreComplete} 首　碟号未齐 {data.optionalMissing} 首
      </p>
      <p>
        {Object.entries(data.states)
          .map(([key, n]) => key + " " + n + " 项")
          .join("　")}
      </p>
      <p>
        {Object.entries(data.fields).map(([k, v]) => (
          <span key={k}>
            {labels[k] || k}（{data.levels[k]}） {percent(v)}　
          </span>
        ))}
      </p>
    </details>
  );
}
