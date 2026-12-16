import { createRoot } from 'react-dom/client';
import '../shared/base.css';
import Configuration from '../features/configuration/Configuration';
import Control from '../features/ppap_node/Control';
import { connect, request } from './client';

connect(view => {
  const root = document.getElementById('root')!;
  const layout = view.entry === 'reader' ? 'reader' : view.entry === 'mobile' ? 'full' : 'web';
  createRoot(root).render(view.entry === 'configuration' ? <Configuration /> :
    <Control layout={layout} fullScreen={view.fullScreen} readerRound={view.readerRound} />);
  if (layout === 'web') {
    new ResizeObserver(() => {
      void request('height', Math.ceil(root.getBoundingClientRect().height));
    }).observe(root);
  }
});
