type Change = {
  field: string;
  old: string;
  target: string;
  reason: string;
  review: boolean;
  source: string;
};
export type Row = {
  skippedYear?: boolean;
  artist?: string;
  album?: string;
  origin?: string;
  reason?: string;
  id: number;
  title: string;
  path?: string;
  names?: Omit<Change, "field" | "source">[];
  changes: Change[];
  size?: number;
  cloudBackup?: boolean;
  status: string;
  token?: string;
  originalStatus?: string;
  nasCleared?: boolean;
};
export const names: Record<string, string> = {
  title: "曲名",
  artist: "歌手",
  album: "专辑",
  albumArtist: "专辑艺术家",
  year: "年份",
  track: "音轨",
  discNumber: "碟号",
  genre: "流派",
  composer: "作曲",
  lyricist: "作词",
  coverArt: "封面",
  lyrics: "歌词",
};

export type Page = {
  session: string;
  more: boolean;
  writable: boolean;
  cloudSync: boolean;
  mounted: boolean;
  backupReady: boolean;
  writeMounted: boolean;
  rows: Row[];
  indexed: number;
  skipped: number;
  sources: { name: string; prefix: string }[];
};

/** 按实际字节数换算十进制容量，保留未知值。 */
export function capacity(bytes?: number) {
  if (bytes == null) return "—";
  const [unit, factor] =
    bytes >= 1e9
      ? (["GB", 1e9] as const)
      : bytes >= 1e6
        ? (["MB", 1e6] as const)
        : bytes >= 1000
          ? (["KB", 1000] as const)
          : (["B", 1] as const);
  return Number((bytes / factor).toFixed(2)) + " " + unit;
}

/** 未命中路径的记录不作为零字节文件计入合计。 */
export function summary(rows: Row[]) {
  const known = rows.filter((r) => r.size != null);
  const missing = rows.length - known.length;
  const total = capacity(known.reduce((sum, r) => sum + r.size!, 0));
  return (
    "已选择 " +
    rows.length +
    " 个文件，" +
    (missing
      ? (known.length ? "已知 " + total + "，" : "") + missing + " 个大小未知"
      : "共计 " + total)
  );
}

/** 跨页勾选与取消只改动当前操作范围。 */
export function selectRows(current: Set<number>, rows: Row[], add: boolean) {
  const next = new Set(current);
  for (const r of rows)
    if (add) next.add(r.id);
    else next.delete(r.id);
  return next;
}
