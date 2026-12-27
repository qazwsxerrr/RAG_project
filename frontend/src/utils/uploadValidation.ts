import { z } from 'zod';

export const MAX_UPLOAD_FILE_BYTES = 100 * 1024 * 1024;

export const ALLOWED_UPLOAD_EXTENSIONS = ['.pdf', '.docx', '.pptx', '.md', '.txt'] as const;

export type AllowedUploadExtension = (typeof ALLOWED_UPLOAD_EXTENSIONS)[number];

export const UPLOAD_ACCEPT_ATTR = ALLOWED_UPLOAD_EXTENSIONS.join(',');

export function getUploadFileExtension(fileName: string): string {
  const trimmed = fileName.trim();
  const lastDot = trimmed.lastIndexOf('.');
  if (lastDot <= 0 || lastDot === trimmed.length - 1) {
    return '';
  }
  return trimmed.slice(lastDot).toLowerCase();
}

const fileInstanceSchema = z.instanceof(File, {
  message: '请选择要上传的文档文件',
});

export const uploadFileSchema = fileInstanceSchema
  .refine(
    (file) => (ALLOWED_UPLOAD_EXTENSIONS as readonly string[]).includes(getUploadFileExtension(file.name)),
    (file) => {
      const ext = getUploadFileExtension(file.name);
      return {
        message: `不支持的文件格式${ext ? `（${ext}）` : ''}，仅支持 ${ALLOWED_UPLOAD_EXTENSIONS.join('、')}`,
      };
    }
  )
  .refine((file) => file.size > 0, {
    message: '文件内容为空（0 B），无法上传',
  })
  .refine((file) => file.size <= MAX_UPLOAD_FILE_BYTES, {
    message: '文件大小超过 100MB 上限，请压缩或拆分后重新上传',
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

const uploadFormFieldsSchema = z.object({
  file: fileInstanceSchema.nullable().pipe(uploadFileSchema),
  kbId: z.string().trim().min(1, '请选择目标知识库'),
  classificationLevel: z
    .number({ invalid_type_error: '请选择有效的文档密级' })
    .int('请选择有效的文档密级')
    .min(1, '文档密级超出有效范围（L1~L4）')
    .max(4, '文档密级超出有效范围（L1~L4）'),
  customFileName: z.string().trim().max(255, '文件名不能超过 255 个字符'),
  category: z.string().trim().max(100, '文档分类不能超过 100 个字符'),
  tags: z
    .array(z.string().trim().min(1, '标签不能为空').max(50, '单个标签不能超过 50 个字符'))
    .max(20, '最多添加 20 个标签'),
});

const uploadFormSchema = uploadFormFieldsSchema
  .extend({
    allowedLevels: z.array(z.number().int().min(1).max(4)),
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
  })
  .transform(({ allowedLevels: _, ...data }) => data);

export type UploadFormValidationInput = z.input<typeof uploadFormSchema>;
export type ValidatedUploadFormData = z.output<typeof uploadFormSchema>;
export type UploadFormField = keyof ValidatedUploadFormData;
export type UploadFormFieldErrors = Partial<Record<UploadFormField, string>>;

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

export function validateUploadForm(
  input: UploadFormValidationInput
): UploadFormValidationResult {
  const parsed = uploadFormSchema.safeParse(input);
  if (parsed.success) {
    return {
      ok: true,
      data: parsed.data,
      fieldErrors: {},
    };
  }

  const rawFieldErrors = parsed.error.flatten().fieldErrors;
  const fieldErrors: UploadFormFieldErrors = {};
  for (const key of Object.keys(uploadFormFieldsSchema.shape) as UploadFormField[]) {
    const firstMsg = rawFieldErrors[key]?.[0];
    if (firstMsg) {
      fieldErrors[key] = firstMsg;
    }
  }

  return {
    ok: false,
    message: parsed.error.issues[0]?.message || '表单校验未通过，请检查填写内容',
    fieldErrors,
  };
}
