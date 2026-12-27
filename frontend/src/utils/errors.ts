export function getErrorMessage(err: unknown, fallback = '操作失败，请稍后重试'): string {
  if (typeof err === 'object' && err !== null) {
    const rec = err as Record<string, unknown>;
    const resp = rec.response as Record<string, unknown> | undefined;
    const data = resp?.data as Record<string, unknown> | undefined;
    const serverDetail = data?.detail ?? data?.message ?? data?.error;
    if (typeof serverDetail === 'string' && serverDetail.trim()) {
      return serverDetail.trim();
    }
    if (err instanceof Error && err.message.trim()) {
      return err.message.trim();
    }
    if (typeof rec.message === 'string' && rec.message.trim()) {
      return rec.message.trim();
    }
  }
  if (typeof err === 'string' && err.trim()) {
    return err.trim();
  }
  return fallback;
}

export function isImeComposing(event: KeyboardEvent): boolean {
  return event.isComposing || event.keyCode === 229;
}
