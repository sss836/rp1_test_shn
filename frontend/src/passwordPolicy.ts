// Mirrors backend/app/core/password_policy.py for immediate feedback; the backend
// still rejects any violation with password_policy_violation.
export const PASSWORD_MIN_LENGTH = 8;
export const ADMIN_PASSWORD_MIN_LENGTH = 12;
export const PASSWORD_POLICY_HINT = "至少 8 位，且不能全是数字";
export const ADMIN_PASSWORD_POLICY_HINT = "至少 12 位，且不能全是数字（系统管理员）";

export function minLengthFor(role?: string | null): number {
  return role === "SYSTEM_ADMIN" ? ADMIN_PASSWORD_MIN_LENGTH : PASSWORD_MIN_LENGTH;
}

export function policyHintFor(role?: string | null): string {
  return role === "SYSTEM_ADMIN" ? ADMIN_PASSWORD_POLICY_HINT : PASSWORD_POLICY_HINT;
}

export function violatesPasswordPolicy(value: string, role?: string | null): boolean {
  // Count code points like Python len(); \p{Nd} matches Python str.isdecimal() (incl. full-width digits).
  return [...value].length < minLengthFor(role) || /^\p{Nd}+$/u.test(value);
}
