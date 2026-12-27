import { reactive } from 'vue';

export interface ConfirmOptions {
  title: string;
  description: string;
  confirmText?: string;
  cancelText?: string;
  variant?: 'danger' | 'primary';
}

interface ConfirmState extends ConfirmOptions {
  open: boolean;
}

const state = reactive<ConfirmState>({
  open: false,
  title: '',
  description: '',
  confirmText: '确认',
  cancelText: '取消',
  variant: 'danger',
});

let resolver: ((confirmed: boolean) => void) | null = null;

export function confirmAction(options: ConfirmOptions): Promise<boolean> {
  if (resolver) resolver(false);
  Object.assign(state, {
    open: true,
    confirmText: '确认',
    cancelText: '取消',
    variant: 'danger',
    ...options,
  });
  return new Promise<boolean>((resolve) => {
    resolver = resolve;
  });
}

export function resolveConfirm(result: boolean): void {
  state.open = false;
  if (resolver) {
    const fn = resolver;
    resolver = null;
    fn(result);
  }
}

export function useConfirmState() {
  return state;
}
