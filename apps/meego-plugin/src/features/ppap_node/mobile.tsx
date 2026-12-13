import { mountControl } from './index';

// The mobile resource of the audit form control. No overview size is configured, so the host shows only its own
// 「查看详情」 in the form and opens the control as a whole page: this entry always draws that page.
export default function main() {
  return mountControl('full');
}
