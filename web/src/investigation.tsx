import { useEffect, useState, type ReactNode } from "react";
import { ArrowLeft, Plus } from "lucide-react";
import { Button, Panel } from "./ui";
import { Insights } from "./insights";
import { Corrections } from "./corrections";
import { Reports } from "./reports";

const views = [
  "质量总览",
  "调查报告",
  "标签修正",
  "专辑曲序",
  "封面复用",
  "失败排查",
] as const;
type View = (typeof views)[number];
export type Entry = View | "发起调查";
type History = { id: number; started: number; kind: string; status: string }[];

/** 从任务详情进入时保留原任务，跨任务进入时默认查看当前分区。 */
export function Investigation({
  scope,
  entry,
  task,
  history,
  fields,
  sources,
  ids,
  busy,
  openOnline,
  selectTracks,
  clearPassword,
  back,
  audit,
  form,
}: {
  scope: string;
  entry?: Entry;
  task: number;
  history: History;
  fields: Record<string, string>;
  sources: string[];
  ids: string[];
  busy: boolean;
  openOnline: (id: string) => void;
  selectTracks: (songs: string[]) => void;
  clearPassword: () => void;
  back: () => void;
  audit: ReactNode;
  form: ReactNode;
}) {
  const [view, setView] = useState<View>(
    entry && entry !== "发起调查" ? entry : "质量总览",
  );
  const [starting, setStarting] = useState(entry === "发起调查" || !scope);
  // 临时密码只供当前调查或重试使用，离开表单时立即清空。
  useEffect(() => {
    if (starting || view === "失败排查") return clearPassword;
  }, [starting, view, clearPassword]);
  const modes = {
    质量总览: "insights",
    专辑曲序: "sequences",
    封面复用: "covers",
  } as const;
  return (
    <div className="investigation">
      <div className="lib-bar investigation-tools">
        {starting ? (
          <>
            {scope && (
              <Button variant="ghost" onClick={() => setStarting(false)}>
                <ArrowLeft />
                {view}
              </Button>
            )}
          </>
        ) : (
          <>
            <select
              aria-label="调查项目"
              value={view}
              onChange={(e) => setView(e.target.value as View)}
            >
              {views.map((v) => (
                <option key={v}>{v}</option>
              ))}
            </select>
            <Button onClick={() => setStarting(true)}>
              <Plus />
              发起调查
            </Button>
          </>
        )}
        {!!task && (
          <Button variant="ghost" onClick={back}>
            返回扫描详情 #{task}
          </Button>
        )}
      </div>
      {starting ? (
        form
      ) : view === "调查报告" ? (
        <Reports
          scope={scope}
          initial={task}
          ids={ids}
          history={history}
          fields={fields}
          sources={sources}
        />
      ) : view === "失败排查" ? (
        audit
      ) : view === "标签修正" ? (
        <Corrections
          scope={scope}
          fields={fields}
          busy={busy}
          openOnline={openOnline}
          sample={(songs) => {
            selectTracks(songs);
            setStarting(true);
            document.querySelector(".investigation")?.scrollIntoView();
          }}
        />
      ) : (
        <Insights key={view} scope={scope} mode={modes[view]} fields={fields} />
      )}
    </div>
  );
}

export type InvestigationOptions = {
  single?: string;
  batch?: boolean;
  local?: boolean;
  sidecars?: boolean;
  inspectId3?: boolean;
  part?: string;
  resource?: string;
};

/** 只提交当前调查方式适用的读取选项。 */
export function InvestigationForm({
  ids,
  clear,
  credentials,
  blocked,
  scope,
  total,
  range,
  run,
  passive,
  dropped,
}: {
  ids: string[];
  clear: () => void;
  credentials: ReactNode;
  blocked: string;
  scope: string;
  total: number;
  range: string;
  run: (action: string, options: InvestigationOptions) => Promise<void>;
  passive: boolean;
  dropped: number;
}) {
  const [target, setTarget] = useState(ids.length ? "selected" : "single");
  const [sample, setSample] = useState("");
  const [kind, setKind] = useState("probe");
  const [local, setLocal] = useState(false);
  const [inspect, setInspect] = useState(false);
  const [sidecars, setSidecars] = useState(false);
  const [part, setPart] = useState("both");
  const [resource, setResource] = useState("");
  const single = target === "single";
  const batch = target === "batch";
  const action = single || (batch && kind === "search") ? "probe" : kind;
  const audio = action === "tags" || action === "probe";
  const companions = action === "companions";
  const ready = single ? sample.trim() : batch ? scope && total : ids.length;
  return (
    <Panel title="发起调查">
      <div className="lib-bar">
        <label>
          调查范围
          <select value={target} onChange={(e) => setTarget(e.target.value)}>
            <option value="single">指定单曲</option>
            {!!ids.length && (
              <option value="selected">已选 {ids.length} 首</option>
            )}
            {!!scope && <option value="batch">全部匹配曲目</option>}
          </select>
        </label>
        {single ? (
          <label>
            单曲 ID
            <input
              placeholder="极音乐歌曲 ID"
              maxLength={256}
              value={sample}
              onChange={(e) => setSample(e.target.value)}
            />
          </label>
        ) : (
          <label>
            调查方式
            <select value={action} onChange={(e) => setKind(e.target.value)}>
              <option value="probe">对照调查</option>
              <option value="tags">读取标签</option>
              <option value="companions">伴随文件扫描</option>
              {!batch && <option value="search">搜索回查</option>}
            </select>
          </label>
        )}
        {target === "selected" && (
          <Button
            variant="ghost"
            onClick={() => {
              clear();
              setTarget("single");
            }}
          >
            清空选择
          </Button>
        )}
      </div>
      {batch && (
        <p className="muted">
          {range}　匹配 {total} 首，排除待确认曲目后再确认数量。
        </p>
      )}
      {action !== "search" && (
        <div className="lib-bar">
          <label>
            原曲来源
            <select
              value={local ? "local" : "115"}
              onChange={(e) => setLocal(e.target.value === "local")}
            >
              <option value="115">115 网盘</option>
              <option value="local">NAS 只读目录</option>
            </select>
          </label>
          {audio && (
            <>
              <label>
                <input
                  type="checkbox"
                  checked={sidecars}
                  onChange={(e) => setSidecars(e.target.checked)}
                />
                读取同目录歌词与封面
              </label>
              <label>
                <input
                  type="checkbox"
                  checked={inspect}
                  onChange={(e) => setInspect(e.target.checked)}
                />
                核查 MP3 的 ID3 来源
              </label>
            </>
          )}
          {companions && (
            <>
              <label>
                伴随类型
                <select value={part} onChange={(e) => setPart(e.target.value)}>
                  <option value="both">封面和 LRC</option>
                  <option value="cover">仅封面</option>
                  <option value="lrc">仅 LRC</option>
                </select>
              </label>
              {batch && (
                <label>
                  伴随范围
                  <select
                    value={resource}
                    onChange={(e) => setResource(e.target.value)}
                  >
                    <option value="">全部匹配曲目</option>
                    <option value="cover">缺封面</option>
                    <option value="lrc">缺歌词</option>
                    <option value="both">缺封面或歌词</option>
                  </select>
                </label>
              )}
            </>
          )}
        </div>
      )}
      <p className="muted">
        {audio
          ? (action === "probe"
              ? "核对搜索、详情、封面、歌词和原曲标签。"
              : "读取原曲标签。") + "每首最多读取 8 MiB。"
          : companions
            ? "仅检查同目录文件，不读取原曲正文。"
            : "使用已验证的详情回查搜索结果，不读取原曲。"}
      </p>
      {credentials}
      <div className="lib-bar">
        <Button
          disabled={!!blocked || !ready}
          job={() =>
            run(action, {
              single: single ? sample.trim() : undefined,
              batch,
              local: action !== "search" && local,
              sidecars: audio && sidecars,
              inspectId3: audio && inspect,
              part: companions ? part : "both",
              resource: companions && batch ? resource : "",
            })
          }
        >
          {single
            ? "按 ID 调查单曲"
            : batch
              ? "预览调查范围"
              : "开始调查 " + ids.length + " 首"}
        </Button>
        {blocked && <span role="status">{blocked}</span>}
      </div>
      <details>
        <summary>被动采集</summary>
        <p>
          {passive ? "已开启" : "已关闭，跟随运行日志歌名开关"}　本次运行丢弃{" "}
          {dropped} 条
        </p>
      </details>
    </Panel>
  );
}
