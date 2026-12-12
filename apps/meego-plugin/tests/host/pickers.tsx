// Only the controlled values and callbacks are simulated. Popup placement is verified in Feishu.
import React from 'react';
import type { IDatePickerProps, ISelectProps } from '@lark-project/ui-kit-plugin';

export function Select({ disabled, value, optionList, onChange, onClear }: ISelectProps) {
  return <select disabled={disabled} value={value ?? ''} onChange={({ target }) =>
    target.value ? onChange?.(target.value, optionList.find(option => option.value === target.value)) : onClear?.()}>
    <option value="" />
    {optionList.map(option => <option key={option.value} value={option.value}>{option.label}</option>)}
  </select>;
}

export function DatePicker({ disabled, value, onChange, onClear }: IDatePickerProps) {
  return <input type="date" disabled={disabled} value={value instanceof Date ? value.toLocaleDateString('sv-SE') : ''}
    onChange={({ target }) => target.value ? onChange?.(new Date(target.value + 'T00:00:00'), target.value) : onClear?.()} />;
}
