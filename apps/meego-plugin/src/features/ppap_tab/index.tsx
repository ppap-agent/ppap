import { mount } from './bootstrap';
import { isMobileHost, reviewContext, workItem } from './host';

export default function main() {
  return mount({
    desktopTab: !isMobileHost(),
    read: async () => ({ item: workItem(await window.JSSDK.tab.getContext()) }),
  });
}

// Named UI export consumed by JSSDK.modal.open, not a separately published resource.
export function ppapReview() {
  return mount({
    desktopTab: false,
    read: async () => reviewContext(await (await window.JSSDK.Context.load()).getCustomContext()),
    close: () => window.JSSDK.containerModal.close(),
  });
}
