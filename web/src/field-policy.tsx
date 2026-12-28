import { useState } from "react";
import { api } from "./api";
import { Button, notify } from "./ui";

type Levels = Record<string, string>;
type Presets = Record<string, Levels>;

function identify(levels: Levels, presets: Presets) {
  return (
    Object.keys(presets).find((name) =>
      Object.keys(levels).every((k) => presets[name][k] === levels[k]),
    ) ?? "自定义模式"
  );
}

/** 独立编辑当前分区的字段规则，保存时检查是否被其他页面改动。 */
export function FieldPolicy({
  scope,
  levels,
  labels,
  presets,
  refresh,
}: {
  scope: string;
  levels: Levels;
  labels: Levels;
  presets: Presets;
  refresh: () => Promise<void>;
}) {
  const [draft, set] = useState(levels);
  const [custom, customize] = useState(false);
  const [saving, busy] = useState(false);
  const changed = Object.keys(levels).some((k) => draft[k] !== levels[k]);
  const name = identify(levels, presets);
  async function persist(next: Levels) {
    busy(true);
    try {
      await api("batch", {
        action: "policy_save",
        scope,
        levels: next,
        previous: levels,
      });
      set(next);
      customize(false);
      await refresh();
      notify("已保存当前资料库的补全策略");
    } finally {
      busy(false);
    }
  }
  return (
    <details className="lib-task">
      <summary>
        补全策略　<strong>{name}</strong>
        {changed && "　有未保存修改"}
      </summary>
      <p>
        核心和高优先级计入核心完整率。中优先级也会主动补全。全部完整率始终统计九项。
      </p>
      <div className="lib-bar">
        <label>
          字段优先级方案{" "}
          <select
            disabled={saving}
            value={custom ? "自定义模式" : identify(draft, presets)}
            onChange={(e) => {
              const value = e.target.value;
              customize(value === "自定义模式");
              if (presets[value]) set(presets[value]);
            }}
          >
            {[...Object.keys(presets), "自定义模式"].map((n) => (
              <option key={n}>{n}</option>
            ))}
          </select>
        </label>
      </div>
      <div className="policy-fields">
        {Object.entries(draft).map(([k, v]) => (
          <label key={k}>
            {labels[k] || k}
            <select
              aria-label={labels[k] + "优先级"}
              value={v}
              disabled={saving || k === "artist" || k === "title"}
              onChange={(e) => {
                customize(true);
                set({ ...draft, [k]: e.target.value });
              }}
            >
              {["核心", "高", "中", "可选", "忽略"].map((level) => (
                <option key={level}>{level}</option>
              ))}
            </select>
          </label>
        ))}
      </div>
      <p>
        可选字段随其他任务补全，忽略字段不自动查询或写入。多碟线索和单独指定碟号可触发可选碟号查询。
      </p>
      <p>
        保存后应用于当前资料库的新批次。已有批次保留原策略，可在重评已有候选中离线预览新规则。
      </p>
      <div className="lib-bar">
        <Button disabled={saving || !changed} job={() => persist(draft)}>
          保存补全策略
        </Button>
        <Button
          variant="outline"
          disabled={saving || (!changed && name === "推荐模式")}
          job={() => persist(presets["推荐模式"])}
        >
          恢复推荐策略
        </Button>
        {changed && (
          <Button
            variant="ghost"
            disabled={saving}
            onClick={() => {
              set(levels);
              customize(false);
            }}
          >
            取消修改
          </Button>
        )}
      </div>
    </details>
  );
}
