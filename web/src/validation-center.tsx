import { useEffect, useState, type ReactNode } from "react";
import { ArrowLeft, ChevronRight, Plus } from "lucide-react";
import { api, when } from "./api";
import { Button } from "./ui";
import { Forecast } from "./forecast";
import { Writeback } from "./writeback";
import { Validation } from "./validation";

type Task = { id: number; batch: number };
type History = {
  batches: { id: number; stamp: number }[];
  tasks: (Task & { state: string; stamp: number; count: number })[];
  more: boolean;
};

export function ValidationCenter({
  writePreview,
  saved,
  scope,
  fields,
  seed,
  openBatch,
  openJob,
  investigate,
  leaveInvestigation,
  children,
}: {
  writePreview?: boolean;
  saved: string;
  scope: string;
  fields: Record<string, string>;
  seed: number;
  investigate: boolean;
  leaveInvestigation: () => void;
  children: ReactNode;
  openJob: (id: number) => void;
  openBatch: (id: number) => void;
}) {
  const [view, setView] = useState(
    writePreview
      ? "原文件整理"
      : investigate || !scope
        ? "资料调查"
        : seed
          ? "样本验证"
          : "全库评估",
  );
  const samples = view === "样本验证";
  const [visited, markVisited] = useState(investigate || !scope);
  const [active, setActive] = useState<Task>();
  const [batch, setBatch] = useState(seed);
  const [page, setPage] = useState(0);
  const [creating, setCreating] = useState(false);
  const [source, setSource] = useState(seed);
  const [count, setCount] = useState(50);
  const [data, setData] = useState<History>();
  const [retry, reload] = useState(0);
  const [error, setError] = useState("");

  useEffect(() => {
    if (!scope || !samples || active) return;
    const controller = new AbortController();
    setError("");
    setData(undefined);
    let timer: number;
    async function readHistory() {
      try {
        const result = await api<History>(
          "validation",
          { action: "history", scope, batch, page },
          controller.signal,
        );
        if (controller.signal.aborted) return;
        setData(result);
        if (result.tasks.some((task) => task.state === "运行中"))
          timer = window.setTimeout(readHistory, 5000);
      } catch (e) {
        if (!controller.signal.aborted) setError(String(e));
      }
    }
    void readHistory();
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [scope, samples, active, batch, page, retry]);

  function filter(id: number) {
    setBatch(id);
    setPage(0);
    setCreating(false);
  }

  const options = data?.batches.map((b) => (
    <option key={b.id} value={b.id}>
      补全 #{b.id}　{when(b.stamp)}
    </option>
  ));
  return (
    <div className="validation-center">
      <div className="validation-switch" role="group" aria-label="验证范围">
        {["全库评估", "样本验证", "资料调查", "原文件整理"].map((name) => (
          <button
            key={name}
            type="button"
            aria-pressed={view === name}
            disabled={!scope && name !== "资料调查"}
            onClick={() => {
              if (view === "资料调查" && name !== view) leaveInvestigation();
              setView(name);
              if (name === "资料调查") markVisited(true);
            }}
          >
            {name}
          </button>
        ))}
      </div>
      <div hidden={view !== "资料调查"}>{visited && children}</div>
      <div hidden={view !== "原文件整理"}>
        <Writeback
          openJob={openJob}
          active={view === "原文件整理"}
          key={scope + saved}
          scope={scope}
          saved={saved}
        />
      </div>
      <div hidden={view !== "全库评估"}>
        <Forecast scope={scope} fields={fields} />
      </div>
      <div hidden={!samples}>
        {active ? (
          <Validation
            key={active.id}
            scope={scope}
            batch={active.batch}
            trial={active.id}
            fields={fields}
            back={() => setActive(undefined)}
            openBatch={openBatch}
          />
        ) : (
          <section className="validation-list">
            <div className="validation-bar">
              <h2>验证任务</h2>
              {seed > 0 && (
                <Button variant="ghost" onClick={() => openBatch(seed)}>
                  <ArrowLeft />
                  返回补全 #{seed}
                </Button>
              )}
              {data && data.batches.length > 0 && !creating && (
                <>
                  <select
                    aria-label="筛选补全批次"
                    value={batch}
                    onChange={(e) => filter(Number(e.target.value))}
                  >
                    <option value={0}>全部批次</option>
                    {options}
                  </select>
                  <Button
                    onClick={() => {
                      setSource(batch || data.batches[0].id);
                      setCreating(true);
                    }}
                  >
                    <Plus />
                    新建验证
                  </Button>
                </>
              )}
            </div>
            {error ? (
              <div role="alert">
                {error}{" "}
                <Button variant="outline" onClick={() => reload(retry + 1)}>
                  重试
                </Button>
              </div>
            ) : !data ? (
              <p role="status">正在读取验证任务…</p>
            ) : creating ? (
              <div className="trial-actions validation-create">
                <label>
                  来源批次
                  <select
                    value={source}
                    onChange={(e) => setSource(Number(e.target.value))}
                  >
                    {options}
                  </select>
                </label>
                <label>
                  样本数量
                  <select
                    value={count}
                    onChange={(e) => setCount(Number(e.target.value))}
                  >
                    {[50, 75, 100].map((n) => (
                      <option key={n} value={n}>
                        {n} 首
                      </option>
                    ))}
                  </select>
                </label>
                <Button
                  job={async () => {
                    const result = await api<{ trial: number }>("validation", {
                      action: "create",
                      scope,
                      batch: source,
                      count,
                    });
                    filter(batch && batch !== source ? source : batch);
                    setActive({ id: result.trial, batch: source });
                  }}
                >
                  固定样本
                </Button>
                <Button variant="ghost" onClick={() => setCreating(false)}>
                  取消
                </Button>
              </div>
            ) : (
              <>
                {data.tasks.length ? (
                  <div className="validation-history">
                    <div className="validation-columns" aria-hidden="true">
                      <span>验证编号</span>
                      <span>来源批次</span>
                      <span>样本数量</span>
                      <span>状态</span>
                      <span>创建时间</span>
                    </div>
                    {data.tasks.map((task) => (
                      <button
                        key={task.id}
                        className="validation-columns"
                        type="button"
                        onClick={() => setActive(task)}
                      >
                        <strong>验证 #{task.id}</strong>
                        <span>补全 #{task.batch}</span>
                        <span>{task.count} 首</span>
                        <span
                          className={task.state === "运行中" ? "success" : ""}
                        >
                          {task.state}
                        </span>
                        <time>{when(task.stamp)}</time>
                        <ChevronRight />
                      </button>
                    ))}
                  </div>
                ) : (
                  <p className="empty">
                    {!data.batches.length
                      ? "暂无可用批次，请先完成一次批量补全。"
                      : batch
                        ? "此批次暂无验证任务"
                        : "暂无验证任务"}
                  </p>
                )}
                {(!!page || data.more) && (
                  <div className="trial-actions">
                    <Button
                      variant="outline"
                      disabled={!page}
                      onClick={() => setPage(page - 1)}
                    >
                      上一页
                    </Button>
                    第 {page + 1} 页
                    <Button
                      variant="outline"
                      disabled={!data.more}
                      onClick={() => setPage(page + 1)}
                    >
                      下一页
                    </Button>
                  </div>
                )}
              </>
            )}
          </section>
        )}
      </div>
    </div>
  );
}
