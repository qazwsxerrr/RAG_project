import { describe, expect, it } from 'vitest';
import {
  ALLOWED_UPLOAD_EXTENSIONS,
  MAX_UPLOAD_FILE_BYTES,
  validateUploadFile,
  validateUploadForm,
} from '@/utils/uploadValidation';

function createSizedFile(name: string, size: number, type = 'application/octet-stream'): File {
  const file = new File(size > 0 ? ['a'] : [], name, { type });
  Object.defineProperty(file, 'size', {
    value: size,
    configurable: true,
  });
  return file;
}

describe('uploadValidation', () => {
  describe('validateUploadFile', () => {
    it.each([
      'report.pdf',
      'spec.docx',
      'slides.pptx',
      'guide.md',
      'notes.txt',
      'ANNUAL_REPORT.PDF',
      'README.MD',
      'Mixed.Docx',
      'archive.v2.TXT',
    ])('allows supported extension: %s', (fileName) => {
      const file = createSizedFile(fileName, 1024);
      expect(validateUploadFile(file)).toEqual({ ok: true });
    });

    it('exposes the expected 5 extensions and 100MB limit', () => {
      expect(ALLOWED_UPLOAD_EXTENSIONS).toEqual(['.pdf', '.docx', '.pptx', '.md', '.txt']);
      expect(MAX_UPLOAD_FILE_BYTES).toBe(100 * 1024 * 1024);
    });

    it.each(['malware.exe', 'bundle.zip', 'diagram.png', 'no-extension', '.pdf'])(
      'rejects disallowed or missing extension: %s',
      (fileName) => {
        const file = createSizedFile(fileName, 1024);
        const result = validateUploadFile(file);
        expect(result.ok).toBe(false);
        if (!result.ok) {
          expect(result.message).toContain('不支持的文件格式');
        }
      }
    );

    it('rejects empty 0B files', () => {
      const emptyFile = createSizedFile('empty.pdf', 0);
      const result = validateUploadFile(emptyFile);
      expect(result.ok).toBe(false);
      if (!result.ok) {
        expect(result.message).toContain('为空');
      }
    });

    it('accepts exact 100MB boundary and rejects 100MB + 1B', () => {
      const exactLimit = createSizedFile('exact.pdf', MAX_UPLOAD_FILE_BYTES);
      expect(validateUploadFile(exactLimit)).toEqual({ ok: true });

      const overLimit = createSizedFile('oversized.pdf', MAX_UPLOAD_FILE_BYTES + 1);
      const result = validateUploadFile(overLimit);
      expect(result.ok).toBe(false);
      if (!result.ok) {
        expect(result.message).toContain('100MB');
      }
    });
  });

  describe('validateUploadForm', () => {
    const validFile = createSizedFile('design.md', 2048);

    it('passes valid form input and trims string fields', () => {
      const result = validateUploadForm({
        file: validFile,
        kbId: ' kb-001 ',
        classificationLevel: 2,
        allowedLevels: [1, 2, 3],
        customFileName: ' 设计文档.md ',
        category: ' 技术规范 ',
        tags: [' RAG ', '知识库'],
      });

      expect(result.ok).toBe(true);
      if (result.ok) {
        expect(result.data.kbId).toBe('kb-001');
        expect(result.data.customFileName).toBe('设计文档.md');
        expect(result.data.category).toBe('技术规范');
        expect(result.data.tags).toEqual(['RAG', '知识库']);
        expect(result.fieldErrors).toEqual({});
      }
    });

    it('rejects null file and invalid file', () => {
      const missingRes = validateUploadForm({
        file: null,
        kbId: 'kb-001',
        classificationLevel: 1,
        allowedLevels: [1, 2],
        customFileName: '',
        category: '',
        tags: [],
      });
      expect(missingRes.ok).toBe(false);
      expect(missingRes.fieldErrors.file).toBeTruthy();

      const badExtRes = validateUploadForm({
        file: createSizedFile('photo.png', 512),
        kbId: 'kb-001',
        classificationLevel: 1,
        allowedLevels: [1, 2],
        customFileName: '',
        category: '',
        tags: [],
      });
      expect(badExtRes.ok).toBe(false);
      expect(badExtRes.fieldErrors.file).toContain('不支持的文件格式');
    });

    it('rejects empty kbId', () => {
      const result = validateUploadForm({
        file: validFile,
        kbId: '   ',
        classificationLevel: 1,
        allowedLevels: [1, 2],
        customFileName: 'design.md',
        category: '技术规范',
        tags: [],
      });
      expect(result.ok).toBe(false);
      expect(result.fieldErrors.kbId).toBe('请选择目标知识库');
    });

    it('rejects classificationLevel outside allowedLevels or empty allowedLevels', () => {
      const outOfRange = validateUploadForm({
        file: validFile,
        kbId: 'kb-001',
        classificationLevel: 4,
        allowedLevels: [1, 2],
        customFileName: 'design.md',
        category: '技术规范',
        tags: [],
      });
      expect(outOfRange.ok).toBe(false);
      expect(outOfRange.fieldErrors.classificationLevel).toContain('超出目标知识库允许范围');

      const emptyAllowed = validateUploadForm({
        file: validFile,
        kbId: 'kb-001',
        classificationLevel: 1,
        allowedLevels: [],
        customFileName: 'design.md',
        category: '技术规范',
        tags: [],
      });
      expect(emptyAllowed.ok).toBe(false);
      expect(emptyAllowed.fieldErrors.classificationLevel).toBeTruthy();

      const invalidLevel = validateUploadForm({
        file: validFile,
        kbId: 'kb-001',
        classificationLevel: 5,
        allowedLevels: [1, 2, 3, 4],
        customFileName: 'design.md',
        category: '技术规范',
        tags: [],
      });
      expect(invalidLevel.ok).toBe(false);
      expect(invalidLevel.fieldErrors.classificationLevel).toBeTruthy();
    });
  });
});
