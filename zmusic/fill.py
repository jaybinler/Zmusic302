"""补全策略和当前待办投影。历史批次的状态与候选保持原样。"""

MIGRATION = """
BEGIN;
CREATE TABLE IF NOT EXISTS fill_modes(scope TEXT PRIMARY KEY,mode TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS fill_metrics(batch INTEGER,track INTEGER,parent INTEGER,route TEXT,network INTEGER,
 PRIMARY KEY(batch,track), FOREIGN KEY(batch,track) REFERENCES batch_items(batch,track) ON DELETE CASCADE);
CREATE INDEX IF NOT EXISTS fill_parent ON fill_metrics(parent,track);
PRAGMA user_version=11;
COMMIT;
"""

# 子批次真正完成该曲后才接管待办。回退自动恢复父项，失败、中断不转移。
ITEMS = """WITH live AS (
 SELECT i.*,CASE
 WHEN i.state!='待复核' THEN i.state
 WHEN b.state='已回退' THEN '已回退'
 WHEN EXISTS(SELECT 1 FROM fill_metrics f JOIN batches child ON child.id=f.batch
 WHERE f.parent=i.batch AND f.track=i.track AND child.state!='已回退') THEN '已转交'
 WHEN m.route='等待重试' AND (b.state='已取消' OR NOT EXISTS(SELECT 1 FROM fill_diagnostics d WHERE d.batch=i.batch AND d.track=i.track AND d.due IS NOT NULL)) THEN '重试已结束'
 ELSE coalesce(m.route,i.state) END AS route
 FROM batch_items i JOIN batches b ON b.id=i.batch
 LEFT JOIN fill_metrics m ON i.batch=m.batch AND i.track=m.track)
"""
