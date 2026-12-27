# PostgreSQL + ParadeDB `pg_search` BM25 迁移与部署指南

本项目已移除独立 Tantivy 文件索引（`bm25_index.py`）、签名核验、文件锁与提交后同步钩子，改为直接使用 PostgreSQL 16 + ParadeDB `pg_search` 扩展提供事务一致的原生 BM25 检索。

## 一、版本与扩展前置要求

- **PostgreSQL**：`16`
- **ParadeDB `pg_search`**：`>= 0.28`（本地实测验证版本：`0.28.4`，镜像 `paradedb/paradedb:0.28.4-pg16`）
- **其他必需扩展**：`pgvector`（镜像内置 `0.8.7`）、`pgcrypto`
- **`postgresql.conf`**：`shared_preload_libraries` 必须包含 `pg_search`（更改后需重启 PostgreSQL）。

> **重要**：`init_db()` 会直接执行 `CREATE EXTENSION IF NOT EXISTS pg_search;` 并串行执行 [001_pg_search_bm25.sql](../backend/migrations/001_pg_search_bm25.sql)。若目标数据库未安装或未预加载 `pg_search`，后端启动将**快速失败**（无降级或回退逻辑）。

## 二、部署方案

### 方案 A（推荐）：使用 ParadeDB 官方镜像（Docker）

`paradedb/paradedb:0.28.4-pg16` 已内置 PostgreSQL 16、`pg_search 0.28.4`、`pgvector 0.8.7`、`pgcrypto`，并默认在 `shared_preload_libraries` 中预加载 `pg_search`。

- **本地开发/共享数据库（`ai-postgres`）**：将数据库容器镜像从 `pgvector/pgvector:pg16` 升级为 `paradedb/paradedb:0.28.4-pg16`（保持原有数据卷备份后再切换，大版本均为 PG 16，仍建议先 `pg_dump` 备份）。
- **独立验证示例（不触碰现有 5432 实例）**：
  ```bash
  docker run -d --name rag-pg-search-test \
    -e POSTGRES_USER=postgres \
    -e POSTGRES_PASSWORD=postgres_password \
    -e POSTGRES_DB=rag_enterprise \
    -p 127.0.0.1:5433:5432 \
    paradedb/paradedb:0.28.4-pg16
  ```
- **腾讯云 Lighthouse（`pg-rag`）**：先对 `pg-rag` 执行全库备份（`pg_dumpall` 或 `pg_dump -Fc`），将 `pg-rag` 镜像切换为 `paradedb/paradedb:0.28.4-pg16` 并重启，确认 `shared_preload_libraries` 包含 `pg_search`。

### 方案 B：在现有 PostgreSQL 16 实例安装 `pg_search`

1. 按 ParadeDB 官方对应 Debian/Ubuntu/RHEL 包安装 `postgresql-16-pg-search`（或自编译对应版本的 `pg_search`）。
2. 在 `postgresql.conf` 中添加（保留已有扩展）：
   ```ini
   shared_preload_libraries = 'pg_search'
   ```
3. 重启 PostgreSQL 服务。
4. 在目标数据库启用扩展：
   ```sql
   CREATE EXTENSION IF NOT EXISTS pg_search;
   ```

## 三、执行幂等迁移

有两种方式（可重复执行，完全幂等）：

1. **后端启动自动执行**：启动 `rag-backend` 时，`init_db()` 会在事务级 Advisory Lock 保护下先创建扩展与表结构，再逐条串行执行 `backend/migrations/001_pg_search_bm25.sql`。
2. **手动提前执行**（须在 `init_db()` 已创建 `knowledge_bases`、`rag_documents`、`rag_document_chunks` 基础表之后执行；务必加 `-1` 单事务执行）：
   ```bash
   psql "$PG_CONNINFO" -1 -v ON_ERROR_STOP=1 -f backend/migrations/001_pg_search_bm25.sql
   ```

迁移脚本完成以下事项：
- 通过 `pg_attribute` 守卫按需新增 `rag_document_chunks.bm25_text TEXT NOT NULL DEFAULT ''`（列已存在时不执行 `ALTER TABLE`，避免常规重启持有 `AccessExclusiveLock`）；
- 创建归一化函数 `rag_normalize_bm25_text` 与拼接函数 `rag_compose_chunk_bm25_text`（覆盖 Unicode CJK/通用/全角标点与零宽不可见字符，纳入 `knowledge_bases.owner_dept_path`、`knowledge_bases.name`、`rag_documents.title`、`rag_document_chunks.content`）；
- 使用 PG 16 原子 `CREATE OR REPLACE TRIGGER` 创建 3 个事务一致触发器（`trg_chunks_sync_bm25_text`、`trg_docs_sync_bm25_text`、`trg_kb_sync_bm25_text`），禁止原地修改 `rag_document_chunks.document_id` 并通过固定锁序防止并发父表改名与子表插入竞态；
- 门控回填存量切片 `bm25_text`（仅在 `idx_chunks_bm25` 尚未创建时全量回填，常规重启仅补齐 `bm25_text = ''` 的遗漏行）；
- 创建 ParadeDB V2 索引 `idx_chunks_bm25`（`USING paradedb (id, (bm25_text::pdb.jieba('trim=true')))`）。

## 四、迁移后核验

```sql
-- 1. 核对扩展与预加载
SHOW shared_preload_libraries;
SELECT extname, extversion FROM pg_extension WHERE extname IN ('vector', 'pgcrypto', 'pg_search');

-- 2. 核对列、触发器与索引
\d+ rag_document_chunks
SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'rag_document_chunks' AND indexname = 'idx_chunks_bm25';
SELECT tgname, tgrelid::regclass FROM pg_trigger WHERE tgname LIKE 'trg_%_sync_bm25_text';

-- 3. 核对查询计划走 ParadeDB 索引（应看到 Custom Scan (ParadeDB Base Scan)）
EXPLAIN SELECT id, pdb.score(id) AS s
FROM rag_document_chunks
WHERE bm25_text ||| '分布式事务'
ORDER BY s DESC, id ASC
LIMIT 10;
```

## 五、旧索引清理与运维说明

- **清理旧目录**：确认新服务上线且检索正常后，可删除宿主机不再挂载的 `./data/bm25_index` 目录。
- **IDF 语义差异**：原独立 Tantivy 方案按租户拆库计算 IDF；迁移至共享表 `rag_document_chunks` 后，BM25 的 IDF 基于全表切片统计（权限隔离仍通过 SQL PDP 在 `LIMIT` 前强制过滤，零越权泄露）。
- **表膨胀与 VACUUM**：ParadeDB 创建索引时会提示设置 `vacuum_index_cleanup = on`（默认自动启用），请保持 PostgreSQL `autovacuum` 正常开启。
- **查询标点处理**：`pdb.jieba('trim=true')` 会过滤空白但保留部分 Unicode 标点与零宽字符，因此在写入触发器（`rag_normalize_bm25_text`）与查询侧（`normalize_bm25_query`）双端使用一致的 Unicode 区间正则剔除空白、中英文/全角标点与零宽字符；纯符号/零宽或空查询直接返回空列表。
- **关闭 `JoinScan` 规划告警日志**：`pg_search 0.28.4` 默认 `paradedb.planner_warnings = 'Warning'`，多表 JOIN 查询会向 PostgreSQL 日志输出 `WARNING: JoinScan not used: at least one relation lacks a ParadeDB index`。如确认使用 `Base Scan + 外层授权过滤`，可在目标库关闭该提示日志：
  ```sql
  ALTER DATABASE rag_enterprise SET paradedb.planner_warnings = 'off';
  ```
- **列延迟加载与多租户扩展**：`DocumentChunk.bm25_text` 已配置 `deferred=True`，避免四路召回（`dense`/`sparse`/`bm25`/`hyde`）将拼接全文无谓回传应用层。若后续多租户数据规模大幅增长，`NormalScanExecState` 跨租户扫描开销上升时，可评估将 `tenant_id` 冗余纳入 `idx_chunks_bm25` 并在索引层前置过滤。

## 六、回滚说明

- 若仅需撤销数据库对象（保留 `pg_search` 扩展）：
  ```sql
  DROP INDEX IF EXISTS idx_chunks_bm25;
  DROP TRIGGER IF EXISTS trg_chunks_sync_bm25_text ON rag_document_chunks;
  DROP TRIGGER IF EXISTS trg_docs_sync_bm25_text ON rag_documents;
  DROP TRIGGER IF EXISTS trg_kb_sync_bm25_text ON knowledge_bases;
  DROP FUNCTION IF EXISTS rag_sync_chunk_bm25_text_trigger();
  DROP FUNCTION IF EXISTS rag_sync_doc_bm25_text_trigger();
  DROP FUNCTION IF EXISTS rag_sync_kb_bm25_text_trigger();
  DROP FUNCTION IF EXISTS rag_compose_chunk_bm25_text(TEXT, TEXT, TEXT, TEXT);
  DROP FUNCTION IF EXISTS rag_normalize_bm25_text(TEXT);
  ALTER TABLE rag_document_chunks DROP COLUMN IF EXISTS bm25_text;
  ```
- 若需回退至旧版 Tantivy 应用代码，请在部署前保留对应 Git 提交与数据库快照；切换回旧镜像后恢复挂载 `./data/bm25_index` 并由启动流程重建索引。
