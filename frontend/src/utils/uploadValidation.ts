import { z } from 'zod';

export const MAX_UPLOAD_FILE_BYTES = 100 * 1024 * 1024;

export const ALLOWED_UPLOAD_EXTENSIONS = ['.pdf', '.docx', '.pptx', '.md', '.txt'] as const;

export type AllowedUploadExtension = (typeof ALLOWED_UPLOAD_EXTENSIONS)[number];

export const UPLOAD_ACCEPT_ATTR = ALLOWED_UPLOAD_EXTENSIONS.join(',');

const ALLOWED_EXTENSION_SET: ReadonlySet<string> = new Set(ALLOWED_UPLOAD_EXTENSIONS);

export function getUploadFileExtension(fileName: string): string {
  const trimmed = fileName.trim();
  const lastDot = trimmed.lastIndexOf('.');
  if (lastDot <= 0 || lastDot === trimmed.length - 1) {
    return '';
  }
  return trimmed.slice(lastDot).toLowerCase();
}

export const uploadFileSchema = z
  .custom<File>((val): val is File => val instanceof File, {
    message: '请选择要上传的文档文件',
  })
  .superRefine((file, ctx) => {
    const ext = getUploadFileExtension(file.name);
    if (!ALLOWED_EXTENSION_SET.has(ext)) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        message: `不支持的文件格式${ext ? `（${ext}）` : ''}，仅支持 ${ALLOWED_UPLOAD_EXTENSIONS.join('、')}`,
      });
      return;
    }

    if (file.size <= 0) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        message: '文件内容为空（0 B），无法上传',
      });
      return;
    }

    if (file.size > MAX_UPLOAD_FILE_BYTES) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        message: '文件大小超过 100MB 上限，请压缩或拆分后重新上传',
      });
    }
  });

export type UploadFileValidationResult =
  | { ok: true }
  | { ok: false; message: string };

export function validateUploadFile(file: File): UploadFileValidationResult {
  const parsed = uploadFileSchema.safeParse(file);
  if (parsed.success) {
    return { ok: true };
  }
  return {
    ok: false,
    message: parsed.error.issues[0]?.message || '文件校验未通过',
  };
}

export interface UploadFormValidationInput {
  file: File | null;
  kbId: string;
  classificationLevel: number;
  allowedLevels: number[];
  customFileName: string;
  category: string;
  tags: string[];
}

export type UploadFormField =
  | 'file'
  | 'kbId'
  | 'classificationLevel'
  | 'customFileName'
  | 'category'
  | 'tags';

export type UploadFormFieldErrors = Partial<Record<UploadFormField, string>>;

export interface ValidatedUploadFormData {
  file: File;
  kbId: string;
  classificationLevel: number;
  customFileName: string;
  category: string;
  tags: string[];
}

export type UploadFormValidationResult =
  | {
      ok: true;
      data: ValidatedUploadFormData;
      fieldErrors: UploadFormFieldErrors;
    }
  | {
      ok: false;
      message: string;
      fieldErrors: UploadFormFieldErrors;
    };

const uploadFormSchema = z
  .object({
    file: uploadFileSchema,
    kbId: z.string().trim().min(1, '请选择目标知识库'),
    classificationLevel: z
      .number({ invalid_type_error: '请选择有效的文档密级' })
      .int('请选择有效的文档密级')
      .min(1, '文档密级超出有效范围（L1~L4）')
      .max(4, '文档密级超出有效范围（L1~L4）'),
    allowedLevels: z.array(z.number().int().min(1).max(4)),
    customFileName: z.string().trim().max(255, '文件名不能超过 255 个字符'),
    category: z.string().trim().max(100, '文档分类不能超过 100 个字符'),
    tags: z
      .array(z.string().trim().min(1, '标签不能为空').max(50, '单个标签不能超过 50 个字符'))
      .max(20, '最多添加 20 个标签'),
  })
  .superRefine((data, ctx) => {
    if (data.allowedLevels.length === 0) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        path: ['classificationLevel'],
        message: '当前目标知识库暂无允许上传的文档密级',
      });
      return;
    }
    if (!data.allowedLevels.includes(data.classificationLevel)) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        path: ['classificationLevel'],
        message: `所选密级 L${data.classificationLevel} 超出目标知识库允许范围`,
      });
    }
  });

const VALID_FIELDS: ReadonlySet<string> = new Set<UploadFormField>([
  'file',
  'kbId',
  'classificationLevel',
  'customFileName',
  'category',
  'tags',
]);

export function validateUploadForm(
  input: UploadFormValidationInput
): UploadFormValidationResult {
  const parsed = uploadFormSchema.safeParse(input);
  if (parsed.success) {
    return {
      ok: true,
      data: {
        file: parsed.data.file,
        kbId: parsed.data.kbId,
        classificationLevel: parsed.data.classificationLevel,
        customFileName: parsed.data.customFileName,
        category: parsed.data.category,
        tags: parsed.data.tags,
      },
      fieldErrors: {},
    };
  }

  const fieldErrors: UploadFormFieldErrors = {};
  for (const issue of parsed.error.issues) {
    const key = issue.path[0];
    if (typeof key === 'string' && VALID_FIELDS.has(key)) {
      const field = key as UploadFormField;
      if (!fieldErrors[field]) {
        fieldErrors[field] = issue.message;
      }
    }
  }

  return {
    ok: false,
    message: parsed.error.issues[0]?.message || '表单校验未通过，请检查填写内容',
    fieldErrors,
  };
}
