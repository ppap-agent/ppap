import { mount } from '../../shell/mount';

export default function main() {
  mount('control');
}

export function AuditReader() {
  mount('reader');
}
