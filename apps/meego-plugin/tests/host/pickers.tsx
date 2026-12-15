// Only the controlled values and callbacks are simulated. Popup placement is verified in Feishu.
import React from 'react';
import type { ISelectProps } from '@lark-project/ui-kit-plugin';

export function Select({ disabled, value, optionList, onChange, onClear }: ISelectProps) {
  return <select disabled={disabled} value={value ?? ''} onChange={({ target }) =>
    target.value ? onChange?.(target.value, optionList.find(option => option.value === target.value)) : onClear?.()}>
    <option value="" />
    {optionList.map(option => <option key={option.value} value={option.value}>{option.label}</option>)}
  </select>;
}
