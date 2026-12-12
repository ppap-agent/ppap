/** Keep the same heading beside its value when columns stack. The original table header remains accessible. */
export function labeled(title: string) {
  return { title, onCell: () => ({ 'data-heading': title }) };
}
