import { cva } from 'class-variance-authority'
import { clsx } from 'clsx'
import { twMerge } from 'tailwind-merge'
import type { ButtonHTMLAttributes } from 'react'

const buttonVariants = cva(
  'inline-flex items-center justify-center gap-2 rounded-lg px-4 py-2 text-sm font-semibold transition focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-teal-700 disabled:opacity-50',
  { variants: { variant: {
    primary: 'bg-teal-800 text-white hover:bg-teal-900',
    outline: 'border border-slate-300 bg-white text-slate-800 hover:bg-slate-100',
  } }, defaultVariants: { variant: 'primary' } }
)

export function Button({variant, className, ...props}: ButtonHTMLAttributes<HTMLButtonElement> & {
  variant?: 'primary' | 'outline'
}) {
  return <button className={twMerge(clsx(buttonVariants({variant}), className))} {...props}/>
}
