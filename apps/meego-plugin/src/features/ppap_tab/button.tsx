import { mount } from './bootstrap';
import { workItem } from './host';

// Feishu can open this plugin UI from the work item or node menu even without a tab.
export default function main() {
  return mount({
    desktopTab: false,
    read: async () => ({ item: workItem(await window.JSSDK.button.getContext()) }),
    close: () => window.JSSDK.containerModal.close(),
  });
}
