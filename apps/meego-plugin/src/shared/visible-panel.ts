import { useEffect, useRef } from 'react';

export function useVisiblePanel<T extends HTMLElement>(enabled = true) {
  const panel = useRef<T>(null);
  useEffect(() => {
    const element = panel.current;
    if (!enabled || !element || window.top === window || typeof IntersectionObserver === 'undefined') return;
    // The desktop iframe can be wider than the pane showing it. Observe the unmodified frame, so resizing
    // the content cannot hide the fact that the host has given us more room again.
    const observer = new IntersectionObserver(entries => {
      const { intersectionRect: visible, boundingClientRect: frame } = entries[entries.length - 1];
      if (visible.width && visible.height) {
        const inset = Math.max(0, Math.ceil(visible.left - frame.left));
        element.style.marginLeft = inset ? `${inset}px` : '';
        element.style.maxWidth = visible.width < frame.width ? `${Math.floor(visible.right - frame.left) - inset}px` : '';
      }
    }, { threshold: Array.from({ length: 501 }, (_, i) => i / 500) });
    observer.observe(document.documentElement);
    return () => observer.disconnect();
  }, [enabled]);
  return panel;
}
