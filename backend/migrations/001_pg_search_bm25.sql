-- backend/migrations/001_pg_search_bm25.sql
-- 幂等迁移脚本：将 BM25 倒排检索迁移至 PostgreSQL 16 + ParadeDB pg_search (验证版本: 0.28.4)
-- 前置条件：
--   1. PostgreSQL 已安装 pg_search 扩展且 shared_preload_libraries 包含 pg_search；
--   2. 基础表 rag_documents、rag_document_chunks、knowledge_bases 已由 init_db() 创建。
-- 手动执行请加 -1 (--single-transaction)：psql "$PG_CONNINFO" -1 -v ON_ERROR_STOP=1 -f backend/migrations/001_pg_search_bm25.sql

CREATE EXTENSION IF NOT EXISTS pg_search;

-- 仅在列不存在时执行 ALTER TABLE，避免常规重启反复对 rag_document_chunks 加 AccessExclusiveLock
DO $do$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_attribute
        WHERE attrelid = 'rag_document_chunks'::regclass
          AND attname = 'bm25_text'
          AND NOT attisdropped
    ) THEN
        ALTER TABLE rag_document_chunks
            ADD COLUMN bm25_text TEXT NOT NULL DEFAULT '';
    END IF;
END
$do$;

-- 归一化 BM25 文本：使用与 locale 无关的 Unicode 区间将空白、中英文/全角标点与零宽字符折叠为单空格，
-- 避免 pdb.jieba('trim=true') 在 ||| (OR) 语义下将纯符号或不可见字符索引/命中为无关结果
CREATE OR REPLACE FUNCTION rag_normalize_bm25_text(raw_text TEXT)
RETURNS TEXT
LANGUAGE sql
IMMUTABLE
AS $fn$
    SELECT btrim(regexp_replace(
        COALESCE(raw_text, ''),
        E'[\\s!"#$%&''()*+,\\-./:;<=>?@\\[\\\\\\]^_`{|}~\u00A0\u00AD\u00B7\u2000-\u206F\u2190-\u27BF\u3000-\u303F\uFEFF\uFF00-\uFF0F\uFF1A-\uFF20\uFF3B-\uFF40\uFF5B-\uFF65\uFFE0-\uFFEE]+',
        ' ',
        'g'
    ));
$fn$;

-- 拼接参与 BM25 召回的完整文本：知识库部门路径 + 知识库名称 + 文档标题 + 切片正文
CREATE OR REPLACE FUNCTION rag_compose_chunk_bm25_text(
    dept_path TEXT,
    kb_name TEXT,
    doc_title TEXT,
    chunk_content TEXT
)
RETURNS TEXT
LANGUAGE sql
IMMUTABLE
AS $fn$
    SELECT rag_normalize_bm25_text(
        concat_ws(
            ' ',
            NULLIF(btrim(COALESCE(dept_path, '')), ''),
            NULLIF(btrim(COALESCE(kb_name, '')), ''),
            NULLIF(btrim(COALESCE(doc_title, '')), ''),
            COALESCE(chunk_content, '')
        )
    );
$fn$;

-- 切片写入/更新触发器：
-- - 禁止原地修改 document_id（避免 PG 在进入 BEFORE UPDATE 前已持 chunk 行锁而导致 chunk -> doc -> kb 反序死锁）；
-- - INSERT：按固定锁序 (rag_documents -> knowledge_bases) 加 FOR SHARE，防止与并发改名竞态；
-- - UPDATE（仅改 content）：不锁父表，避免与父表更新触发器形成反向锁序，依赖切片行锁 + RC 新快照保证最终一致。
CREATE OR REPLACE FUNCTION rag_sync_chunk_bm25_text_trigger()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $fn$
DECLARE
    v_title TEXT;
    v_kb_id UUID;
    v_dept_path TEXT;
    v_kb_name TEXT;
BEGIN
    IF TG_OP = 'UPDATE' AND NEW.document_id IS DISTINCT FROM OLD.document_id THEN
        RAISE EXCEPTION 'rag_document_chunks.document_id 不允许原地修改，请删除并重建切片 (chunk_id=%)', OLD.id;
    END IF;

    IF TG_OP = 'INSERT' THEN
        SELECT d.title, d.kb_id
        INTO v_title, v_kb_id
        FROM rag_documents d
        WHERE d.id = NEW.document_id
        FOR SHARE;

        IF FOUND THEN
            SELECT kb.owner_dept_path, kb.name
            INTO v_dept_path, v_kb_name
            FROM knowledge_bases kb
            WHERE kb.id = v_kb_id
            FOR SHARE;
        END IF;
    ELSE
        SELECT d.title, kb.owner_dept_path, kb.name
        INTO v_title, v_dept_path, v_kb_name
        FROM rag_documents d
        JOIN knowledge_bases kb ON kb.id = d.kb_id
        WHERE d.id = NEW.document_id;
    END IF;

    NEW.bm25_text := rag_compose_chunk_bm25_text(v_dept_path, v_kb_name, v_title, NEW.content);
    RETURN NEW;
END;
$fn$;

-- 文档标题或所属知识库变更触发器：按 id 升序锁定关联切片后刷新 bm25_text
CREATE OR REPLACE FUNCTION rag_sync_doc_bm25_text_trigger()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $fn$
DECLARE
    v_dept_path TEXT;
    v_kb_name TEXT;
BEGIN
    SELECT kb.owner_dept_path, kb.name
    INTO v_dept_path, v_kb_name
    FROM knowledge_bases kb
    WHERE kb.id = NEW.kb_id
    FOR SHARE;

    PERFORM 1
    FROM rag_document_chunks c
    WHERE c.document_id = NEW.id
    ORDER BY c.id ASC
    FOR NO KEY UPDATE OF c;

    UPDATE rag_document_chunks c
    SET bm25_text = rag_compose_chunk_bm25_text(v_dept_path, v_kb_name, NEW.title, c.content)
    WHERE c.document_id = NEW.id;

    RETURN NEW;
END;
$fn$;

-- 知识库名称或部门路径变更触发器：按 id 升序锁定下属全部切片后刷新 bm25_text
CREATE OR REPLACE FUNCTION rag_sync_kb_bm25_text_trigger()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $fn$
BEGIN
    PERFORM 1
    FROM rag_document_chunks c
    JOIN rag_documents d ON d.id = c.document_id
    WHERE d.kb_id = NEW.id
    ORDER BY c.id ASC
    FOR NO KEY UPDATE OF c;

    UPDATE rag_document_chunks c
    SET bm25_text = rag_compose_chunk_bm25_text(NEW.owner_dept_path, NEW.name, d.title, c.content)
    FROM rag_documents d
    WHERE c.document_id = d.id
      AND d.kb_id = NEW.id;

    RETURN NEW;
END;
$fn$;

-- PG 16 原子替换触发器，消除 DROP + CREATE 间的无触发器窗口
CREATE OR REPLACE TRIGGER trg_chunks_sync_bm25_text
BEFORE INSERT OR UPDATE OF document_id, content ON rag_document_chunks
FOR EACH ROW
EXECUTE FUNCTION rag_sync_chunk_bm25_text_trigger();

CREATE OR REPLACE TRIGGER trg_docs_sync_bm25_text
AFTER UPDATE OF title, kb_id ON rag_documents
FOR EACH ROW
WHEN (OLD.title IS DISTINCT FROM NEW.title OR OLD.kb_id IS DISTINCT FROM NEW.kb_id)
EXECUTE FUNCTION rag_sync_doc_bm25_text_trigger();

CREATE OR REPLACE TRIGGER trg_kb_sync_bm25_text
AFTER UPDATE OF name, owner_dept_path ON knowledge_bases
FOR EACH ROW
WHEN (OLD.name IS DISTINCT FROM NEW.name OR OLD.owner_dept_path IS DISTINCT FROM NEW.owner_dept_path)
EXECUTE FUNCTION rag_sync_kb_bm25_text_trigger();

-- 门控回填：仅在索引尚未创建时执行全量对账回填，常规重启仅补齐 bm25_text='' 的遗漏行
DO $do$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_indexes
        WHERE schemaname = current_schema()
          AND tablename = 'rag_document_chunks'
          AND indexname = 'idx_chunks_bm25'
    ) THEN
        UPDATE rag_document_chunks c
        SET bm25_text = rag_compose_chunk_bm25_text(kb.owner_dept_path, kb.name, d.title, c.content)
        FROM rag_documents d
        JOIN knowledge_bases kb ON kb.id = d.kb_id
        WHERE c.document_id = d.id
          AND c.bm25_text IS DISTINCT FROM rag_compose_chunk_bm25_text(kb.owner_dept_path, kb.name, d.title, c.content);
    ELSE
        UPDATE rag_document_chunks c
        SET bm25_text = rag_compose_chunk_bm25_text(kb.owner_dept_path, kb.name, d.title, c.content)
        FROM rag_documents d
        JOIN knowledge_bases kb ON kb.id = d.kb_id
        WHERE c.document_id = d.id
          AND c.bm25_text = ''
          AND rag_compose_chunk_bm25_text(kb.owner_dept_path, kb.name, d.title, c.content) <> '';
    END IF;
END
$do$;

-- ParadeDB V2 BM25 索引（使用 pdb.jieba('trim=true') 实现中文分词并剔除空白词项）
CREATE INDEX IF NOT EXISTS idx_chunks_bm25
ON rag_document_chunks
USING paradedb (id, (bm25_text::pdb.jieba('trim=true')));
