import type { ButtonHTMLAttributes } from 'react'

type Variant = 'primary' | 'secondary' | 'ghost' | 'danger'
type Size = 'sm' | 'md'

/** ADE v2：每视图只有一个填色主操作（黑底），其余描边或文字按钮。 */
const VARIANTS: Record<Variant, string> = {
  primary: 'bg-[#16181d] text-white hover:bg-[#26292e] disabled:bg-[color-mix(in_srgb,var(--ade-ink)_12%,transparent)] disabled:text-ink-3',
  secondary:
    'bg-surface text-ink border border-line-strong hover:bg-surface-2 disabled:text-ink-3 disabled:bg-surface-2',
  ghost: 'text-ink-2 hover:bg-surface-2 disabled:text-ink-3',
  danger: 'bg-surface text-bad border border-[color-mix(in_srgb,var(--ade-bad)_35%,transparent)] hover:bg-[color-mix(in_srgb,var(--ade-bad)_6%,transparent)]',
}

const SIZES: Record<Size, string> = {
  sm: 'h-7 px-2.5 text-13',
  md: 'h-8 px-3 text-14',
}

export interface ButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: Variant
  size?: Size
}

/** 基础按钮：真实 button 元素，键盘可达；圆角 8（控件档）。 */
export function Button({
  variant = 'secondary',
  size = 'md',
  className = '',
  ...rest
}: ButtonProps) {
  return (
    <button
      type="button"
      className={`inline-flex shrink-0 items-center justify-center gap-1.5 rounded-[length:var(--radius-control)] font-medium transition-colors duration-150 disabled:cursor-not-allowed disabled:opacity-80 ${VARIANTS[variant]} ${SIZES[size]} ${className}`}
      {...rest}
    />
  )
}
