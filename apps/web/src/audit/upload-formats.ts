import type {CoverageSource} from './customer-coverage.ts'
import {photoScope} from './customer-register.ts'
import type {UploadInput} from './uploads.ts'

export const suffixOf = (name: string) => /.+(\.[^.]+)$/.exec(name)?.[1].toLowerCase() ?? ''
export function acceptedUploads(customer: string, source?: CoverageSource | null) {
  const documents = source?.document_suffixes ?? ['.xlsx', '.xls', '.xlsm', '.doc', '.docx', '.pdf']
  const photos = customer === photoScope.customer_preference ? source?.photo_suffixes ?? ['.png', '.jpg', '.jpeg', '.webp', '.pdf'] : []
  const images = photos.filter(type => !documents.includes(type))
  const hint = '可多选 Excel / PDF / Word，普通文档每份最多 200 MiB' + (images.length ? '。样品照片支持 PDF、' + images.map(type => type.slice(1).toUpperCase()).join('、') + '，每份最多 64 MiB' : '')
  return {accept: [...documents, ...images].join(','), hint, photos}
}

export function selectionIssue(input: UploadInput, accept: string): string {
  const {file} = input
  if (input.kind === 'feishu' && ['sheet', 'bitable', 'doc', 'docx'].includes(file.type)) return ''
  if (/\.(zip|rar|7z|tar|gz|bz2|xz|tgz)$/i.test(file.name)) return '不支持压缩包。请先解压，再选择原件。'
  if ((input.kind === 'feishu' && file.type !== 'file') || !accept.split(',').includes(suffixOf(file.name))) return '当前客户不支持此格式。请按页面提示改选原件。'
  if (input.kind === 'local' && input.file.size === 0) return '原件为 0 字节，未开始上传。请重新获取原件或排除。'
  if (input.kind === 'local' && input.file.size > 200 * 1024 * 1024) return `文件为 ${input.file.size} 字节，超过 200 MiB。请拆分后重选或排除。`
  return ''
}
