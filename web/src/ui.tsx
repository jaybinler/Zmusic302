import { useState, type ButtonHTMLAttributes, type ReactNode } from "react";
import { Slot } from "@radix-ui/react-slot";
import { cva } from "class-variance-authority";
import { AudioLines, LoaderCircle } from "lucide-react";

const styles = cva("btn inline-flex items-center justify-center gap-2", {
  variants: {
    variant: {
      primary: "primary",
      outline: "outline-btn",
      ghost: "ghost",
      danger: "danger",
    },
  },
  defaultVariants: { variant: "primary" },
});
/** 可组合按钮，等待操作完成时阻止重复提交。 */
export function Button({
  asChild,
  variant,
  job,
  children,
  disabled,
  ...rest
}: ButtonHTMLAttributes<HTMLButtonElement> & {
  asChild?: boolean;
  variant?: "primary" | "outline" | "ghost" | "danger";
  job?: () => Promise<unknown>;
}) {
  const Comp = asChild ? Slot : "button";
  const [busy, set] = useState(false);
  return (
    <Comp
      type="button"
      className={styles({ variant })}
      {...rest}
      disabled={disabled || busy}
      onClick={
        job
          ? async () => {
              set(true);
              try {
                await job();
              } catch (e) {
                notify(String(e));
              } finally {
                set(false);
              }
            }
          : rest.onClick
      }
    >
      {busy ? <LoaderCircle className="animate-spin" /> : children}
    </Comp>
  );
}
/** 显示短暂的操作回执。 */
export function notify(text: string) {
  window.dispatchEvent(new CustomEvent("notice", { detail: text }));
}
/** 控制台标识。 */
export function Logo() {
  return (
    <div className="brand">
      <i>
        <AudioLines />
      </i>
      <strong>
        ZMusic<span>302</span>
      </strong>
    </div>
  );
}
/** 标题及右侧操作。 */
export function Panel({
  title,
  action,
  children,
}: {
  title: string;
  action?: ReactNode;
  children: ReactNode;
}) {
  return (
    <section>
      <div className="row">
        <h2>{title}</h2>
        {action}
      </div>
      {children}
    </section>
  );
}
/** 带持久标签的输入框。 */
export function Field({
  label,
  value,
  set,
  type = "text",
  placeholder,
  readOnly,
}: {
  label: string;
  value: string | number | null;
  set?: (s: string) => void;
  type?: string;
  placeholder?: string;
  readOnly?: boolean;
}) {
  return (
    <label>
      {label}
      <input
        value={value ?? ""}
        type={type}
        placeholder={placeholder}
        readOnly={readOnly}
        autoComplete={type === "password" ? "new-password" : "off"}
        onChange={(e) => set?.(e.target.value)}
      />
    </label>
  );
}
/** 布尔设置开关。 */
export function Toggle({
  label,
  on,
  set,
}: {
  label: string;
  on: boolean;
  set: (b: boolean) => void;
}) {
  return (
    <label className="toggle">
      <input
        type="checkbox"
        checked={on}
        onChange={(e) => set(e.target.checked)}
      />
      {label}
    </label>
  );
}
