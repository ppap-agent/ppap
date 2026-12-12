// The SDK package only ships declarations. LPM supplies the web components at runtime.
import { fileURLToPath } from 'node:url';

export default {
  resolve: { alias: { '@lark-project/ui-kit-plugin': fileURLToPath(new URL('./pickers.tsx', import.meta.url)) } },
};
