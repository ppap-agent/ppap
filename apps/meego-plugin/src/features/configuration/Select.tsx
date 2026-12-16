import { Select as SemiSelect } from '@douyinfe/semi-ui';
import type { SelectProps } from '@douyinfe/semi-ui/lib/es/select';

type Choice = Pick<SelectProps<string>, 'filter' | 'disabled' | 'placeholder' | 'showClear' | 'optionList' | 'value'> & {
  'aria-labelledby': string;
  invalid?: boolean;
  onChange: (value: string | string[] | undefined) => void;
};

// Host UI Kit components run in the SDK document. Keep the accessible name
// and validation on both the trigger and the search box in the hosted document.
export function Select({ invalid, ...props }: Choice) {
  return <SemiSelect {...props} dropdownClassName="configuration-options" dropdownMatchSelectWidth={false} aria-invalid={!!invalid}
    inputProps={{ 'aria-labelledby': props['aria-labelledby'], 'aria-invalid': !!invalid }}
    validateStatus={invalid ? 'error' : 'default'} emptyContent="没有可选的"
    onChange={value => props.onChange(value as string | string[] | undefined)} />;
}
