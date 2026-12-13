import { Select as SemiSelect } from '@douyinfe/semi-ui';
import type { ISelectProps } from '@lark-project/ui-kit-plugin';
import { useContext, useLayoutEffect, useRef } from 'react';
import { ClientUI } from '../../shared/client-ui';

// Older hosts can still edit a mapping without the desktop client library.
type Choice = Pick<ISelectProps, 'filter' | 'multiple' | 'disabled' | 'placeholder' | 'showClear' | 'optionList' | 'value' | 'style'> & {
  'aria-labelledby': string;
  invalid?: boolean;
  onChange: (value: string | string[] | undefined) => void;
};

export function Select({ invalid, ...props }: Choice) {
  const kit = useContext(ClientUI);
  const control = useRef<HTMLDivElement>(null);
  const label = props['aria-labelledby'];
  // UI Kit does not forward the accessible name to its trigger.
  useLayoutEffect(() => {
    control.current?.querySelectorAll('[role="combobox"], input').forEach(element => {
      element.setAttribute('aria-labelledby', label);
      element.setAttribute('aria-invalid', String(!!invalid));
    });
  }, [label, invalid, props.value]);
  if (!kit?.Select) {
    return <SemiSelect {...props} dropdownClassName="configuration-options" aria-invalid={!!invalid}
      inputProps={{ 'aria-labelledby': label, 'aria-invalid': !!invalid }}
      validateStatus={invalid ? 'error' : 'default'} emptyContent="没有可选的"
      onChange={value => props.onChange(value as string | string[] | undefined)} />;
  }
  return <div ref={control} className="configuration-select">
    <kit.Select {...props} style={{ width: '100%' }} onClear={() => props.onChange(undefined)} />
  </div>;
}
