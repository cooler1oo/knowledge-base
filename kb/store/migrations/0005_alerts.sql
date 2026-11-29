-- 告警历史（E-23 T01）。一行 = 一次「打扰过用户」的记录。
--
-- 不记「每次检查的结果」：5 分钟一次、一天 288 行，两周后这张表比 items 大，
-- 而它的价值全在「哪几件事打扰过我」，不在「每次检查看了看」。
--
-- 三条迁移硬规则（kb/store/migrations/README.md）对照：
--   1. 无事务控制语句 —— 迁移器 apply_one 已把整份文件包在事务里
--   2. 只有 create 语句，没有任何删表/清表/删行 —— 改结构用 alter table，
--      清数据手工执行（单机自用没有回滚通道，删数据靠备份）
--   3. 所有 DDL 带 if not exists —— 版本表丢失时能原地重建

create table if not exists alerts (
  id            bigserial primary key,
  -- 故障类别。**稳定标识符，不得改名**：改名会让历史行与新行断开，
  -- 而「上周三为什么没备份」正是靠这个字段做过滤。
  kind          text not null,
  -- 级别。三值枚举用 check 而不是 PG 的 enum 类型：
  -- 加值时 enum 要 alter type（PG 12 之前还不能进事务块，而迁移器把整份
  -- 文件包在一个事务里），而 check 改一行 SQL 就行；
  -- 且本项目没有「级别列表」这种需要被外键引用的场景。
  level         text not null check (level in ('info', 'warn', 'crit')),
  -- 给人看的一句话。邮件正文与首页横幅共用同一句，避免两处措辞不一致。
  message       text not null,
  -- 结构化细节（如 {"freeGb": 12.4, "thresholdGb": 15}）。
  -- 有它才能让 /api/alerts 返回可程序判断的字段，而不只是字符串。
  detail        jsonb not null default '{}'::jsonb,
  -- 首次发现时刻。与 created_at 分开：重复提醒时会插新行，
  -- 但 first_seen_at 要一直指向「这件事最初什么时候开始的」。
  first_seen_at timestamptz not null,
  -- 这一行被写入的时刻（= 这一次通知的时刻）。
  created_at    timestamptz not null default now(),
  -- 恢复时刻。未恢复为 null。
  resolved_at   timestamptz,
  -- 这一次到底有没有推出去。false 表示「检测到了但渠道不可用」，
  -- 用于事后区分「没检测到」与「检测到没发出去」。
  notified      boolean not null default false
);

-- 主查询：某类故障最近发生了什么（「上周三为什么没备份」）。
create index if not exists alerts_kind_created
  on alerts (kind, created_at desc);

-- 首页横幅与 /api/health 的查询：未恢复的告警有哪几条。
-- 部分索引，行数极少，比全表 count 便宜。
create index if not exists alerts_open
  on alerts (kind) where resolved_at is null;