const dialog = document.querySelector('#studio-dialog')
const dialogTitle = document.querySelector('#dialog-title')
const dialogContent = document.querySelector('#dialog-content')
const composer = document.querySelector('#create-form')
const model = document.querySelector('#channel')
const prompt = document.querySelector('#prompt')
const reference = document.querySelector('#reference')
const referenceInput = reference?.querySelector('input')
const referenceLabel = document.querySelector('#reference-label')
const referenceSelection = composer?.querySelector('.reference-selection')
const sizeButton = document.querySelector('#choose-size')
let selectedReference = null

function showSubmission(message, error = false) {
  const notice = composer.querySelector('[data-submit-notice]')
  notice.textContent = message
  notice.classList.toggle('error', error)
  notice.hidden = !message
}

function setReference(next) {
  if (selectedReference?.file) {
    selectedReference.controller?.abort()
    URL.revokeObjectURL(selectedReference.preview)
  }
  selectedReference = next
  if (!next?.file) referenceInput.value = ''
  const thumbnail = referenceSelection.querySelector('img')
  if (next) thumbnail.src = next.preview
  else thumbnail.removeAttribute('src')
  referenceSelection.hidden = !next
  referenceLabel.textContent = next?.file?.name || (next ? uiText("原参考图") : uiText("＋ 参考图"))
}

async function postForm(url, body, signal) {
  const response = await fetch(url, {method: 'POST', body, signal, headers: {Accept: 'application/json'}})
  if (response.redirected) throw new Error(uiText("登录已失效，请刷新页面后重新登录。"))
  if (!response.headers.get('Content-Type')?.includes('application/json')) {
    throw new Error(response.status === 413 ? uiText("参考图不能超过 8 MB。") : uiText("提交失败，请刷新页面后重试。"))
  }
  const result = await response.json()
  if (!response.ok) throw new Error(result.error)
  return result
}

function uploadReference(selection) {
  if (selection.upload) return selection.upload
  const body = new FormData()
  body.set('csrf', composer.elements.csrf.value)
  body.set('image', selection.file)
  selection.controller = new AbortController()
  showSubmission(uiText("正在上传参考图…"))
  selection.upload = postForm(composer.dataset.referenceUpload, body, selection.controller.signal)
    .then(result => {
      if (selectedReference === selection) showSubmission('')
      return result.reference
    })
    .catch(error => {
      selection.upload = null
      throw error
    })
  return selection.upload
}

function element(tag, classes, value) {
  const node = document.createElement(tag)
  if (classes) node.className = classes
  if (value) node.textContent = value
  return node
}

function displayPrice(amount, currency) {
  return new Intl.NumberFormat(undefined, { style:'currency', currency }).format(amount / 1000000)
}

function openDialog(title, body) {
  dialogTitle.textContent = title
  dialogContent.replaceChildren(body)
  if (!dialog.open) dialog.showModal()
}

dialog?.querySelector('[data-close]').addEventListener('click', () => dialog.close())
dialog?.addEventListener('click', event => { if (event.target === dialog) dialog.close() })

const editorPreview = document.querySelector('#editor-preview')
editorPreview?.querySelector('[data-close]').addEventListener('click', () => editorPreview.close())
editorPreview?.addEventListener('click', event => { if (event.target === editorPreview) editorPreview.close() })
editorPreview?.addEventListener('close', () => editorPreview.querySelector('[data-editor-preview-content]').replaceChildren())

const confirmation = document.querySelector('#confirm-dialog')
let pending
document.addEventListener('submit', event => {
  const form = event.target
  const submitter = event.submitter
  const message = submitter?.dataset.confirm || form.dataset.confirm
  if (!message || (pending?.form === form && pending.confirmed)) return
  event.preventDefault()
  pending = { form, submitter, confirmed: false }
  confirmation.querySelector('p').textContent = message
  confirmation.showModal()
})
confirmation?.addEventListener('close', () => {
  const action = pending
  if (confirmation.returnValue === 'yes' && action?.form.isConnected) {
    action.confirmed = true
    action.form.requestSubmit(action.submitter || undefined)
  }
  pending = undefined
  confirmation.returnValue = ''
})

const exampleDialog = document.querySelector('#example-dialog')
const exampleLightbox = document.querySelector('#example-lightbox')
if (exampleDialog && exampleLightbox) {
  const content = exampleDialog.querySelector('[data-example-content]')
  const lightboxContent = exampleLightbox.querySelector('[data-preview-content]')
  let pendingDetail
  for (const panel of [exampleDialog, exampleLightbox]) {
    panel.querySelector('[data-close]').addEventListener('click', () => panel.close())
    panel.addEventListener('click', event => { if (event.target === panel) panel.close() })
  }
  exampleDialog.addEventListener('close', () => {
    if (exampleDialog.open) return
    pendingDetail?.abort()
    content.replaceChildren()
  })
  exampleLightbox.addEventListener('close', () => lightboxContent.replaceChildren())
  document.addEventListener('click', async event => {
    const link = event.target.closest('[data-example-detail]')
    if (!link || event.defaultPrevented || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return
    event.preventDefault()
    pendingDetail?.abort()
    const request = new AbortController()
    pendingDetail = request
    const progress = element('p', 'subtle', uiText("正在读取示例…"))
    progress.setAttribute('role', 'status')
    content.replaceChildren(progress)
    if (!exampleDialog.open) exampleDialog.showModal()
    exampleDialog.scrollTop = 0
    const url = new URL(link.href)
    url.searchParams.set('fragment', '1')
    try {
      const response = await fetch(url, {signal: request.signal, redirect: 'error'})
      if (!response.ok) throw new Error('Example unavailable')
      const data = await response.text()
      if (request.signal.aborted || !exampleDialog.open) return
      const fragment = document.createElement('template')
      fragment.innerHTML = data
      content.replaceChildren(fragment.content)
    } catch {
      if (request.signal.aborted || !exampleDialog.open) return
      const retry = element('a', 'button secondary', uiText("打开示例页面"))
      retry.href = link.href
      content.replaceChildren(element('p', 'notice error', uiText("暂时无法打开示例。")), retry)
    }
  })
}

const signupEmail = document.querySelector('[data-signup-domains]')
if (signupEmail) {
  const domains = JSON.parse(signupEmail.dataset.signupDomains)
  function validateDomain() {
    const [local, domain] = signupEmail.value.trim().toLowerCase().split('@')
    const allowed = domains.includes(domain) || (domains.includes('edu.cn') && domain?.endsWith('.edu.cn'))
    signupEmail.setCustomValidity(local && domain && !allowed ? uiText("该邮箱域名暂未开放注册。") : '')
  }
  signupEmail.addEventListener('input', validateDomain)
  signupEmail.addEventListener('change', validateDomain)
  validateDomain()
}

document.addEventListener('click', event => {
  const target = event.target.closest('[data-dialog], [data-preview], .use-prompt')
  if (!target) return
  if (target.dataset.dialog) {
    const template = document.getElementById(target.dataset.dialog)
    if (template) {
      openDialog(target.dataset.title, template.content.cloneNode(true))
      dialogContent.querySelectorAll('[data-reward-schedule]').forEach(reflectRewardSchedule)
      dialogContent.querySelectorAll('[data-reward-form] [name=trigger]').forEach(trigger => trigger.dispatchEvent(new Event('change', {bubbles:true})))
      dialogContent.querySelectorAll('[data-domain-form]').forEach(renderDomainEditor)
      initializeExampleForms(dialogContent)
    }
  } else if (target.hasAttribute('data-preview')) {
    event.preventDefault()
    const frame = element('figure', 'detail-image')
    const image = element('img')
    image.alt = target.dataset.caption
    image.src = target.href
    frame.append(image)
    if (dialog?.contains(target) && target.closest('form.example-edit') && editorPreview) {
      editorPreview.querySelector('[data-editor-preview-content]').replaceChildren(frame)
      editorPreview.showModal()
    } else if (exampleDialog?.contains(target)) {
      exampleLightbox.querySelector('[data-preview-title]').textContent = target.dataset.caption
      exampleLightbox.querySelector('[data-preview-content]').replaceChildren(frame)
      exampleLightbox.showModal()
    } else {
      openDialog(target.dataset.caption, frame)
    }
  } else if (prompt && !prompt.disabled) {
    prompt.value = target.dataset.prompt
    prompt.dispatchEvent(new Event('input'))
    setReference(null)
    showSubmission('')
    if (target.dataset.editChannel) {
      const canEdit = option => option?.dataset.edit === '1'
      const options = [...model.options].filter(canEdit)
      const channel = options.find(option => option.value === target.dataset.editChannel)
        || (canEdit(model.selectedOptions[0]) ? model.selectedOptions[0] : options[0])
      if (!target.dataset.referenceJob) {
        showSubmission(uiText("这条历史任务没有可用的参考图，请重新选择。"), true)
      } else if (!channel) {
        showSubmission(uiText("暂无支持图生图的模型。"), true)
      } else {
        if (model.value !== channel.value) {
          model.value = channel.value
          model.dispatchEvent(new Event('change', {bubbles: true}))
        }
        setReference({job: target.dataset.referenceJob, preview: target.dataset.referencePreview})
      }
    }
    prompt.focus()
  }
})

function reflectRewardSchedule(select) {
  const form = select.form
  const start = form.querySelector('[data-reward-start]')
  const duration = form.querySelector('[data-reward-duration]')
  const end = form.querySelector('[data-reward-end]')
  const selected = select.value
  start.hidden = !['days', 'range'].includes(selected)
  duration.hidden = selected !== 'days'
  end.hidden = selected !== 'range'
  duration.querySelector('input').required = selected === 'days'
  start.querySelector('input').required = ['days', 'range'].includes(selected)
  end.querySelector('input').required = selected === 'range'
  for (const field of [start, duration, end]) field.querySelector('input').disabled = field.hidden
}

function renderDomainEditor(form) {
  const textarea = form.querySelector('[name=domains]')
  const list = form.querySelector('[data-domain-list]')
  const input = form.querySelector('[data-domain-input]')
  const values = () => [...new Set(textarea.value.split(/[\s,，]+/).map(value => value.trim().toLowerCase()).filter(Boolean))]
  function render() {
    list.replaceChildren()
    for (const domain of values()) {
      const chip = element('button', 'domain-chip domain-remove', `${domain} ×`)
      chip.type = 'button'
      chip.title = uiText("移除 {0}", [domain])
      chip.addEventListener('click', () => {
        textarea.value = values().filter(value => value !== domain).join('\n')
        render()
      })
      list.append(chip)
    }
  }
  function add() {
    const domain = input.value.trim().toLowerCase()
    if (!domain) return
    const all = values()
    if (!all.includes(domain)) all.push(domain)
    textarea.value = all.join('\n')
    input.value = ''
    render()
    input.focus()
  }
  textarea.addEventListener('input', render)
  form.querySelector('[data-domain-add]').addEventListener('click', add)
  input.addEventListener('keydown', event => {
    if (event.key === 'Enter') { event.preventDefault(); add() }
  })
  render()
}

document.addEventListener('change', event => {
  if (event.target.matches('[data-reward-schedule]')) reflectRewardSchedule(event.target)
  if (event.target.matches('[data-reward-form] [name=trigger]')) {
    const period = event.target.form.querySelector('[name=period]')
    const every = period.querySelector('option[value=every]')
    every.disabled = event.target.value !== 'generate'
    if (every.disabled && period.value === 'every') period.value = 'daily'
  }
})

document.addEventListener('click', event => {
  if (event.target.matches('[data-rule-select-all]')) {
    dialogContent.querySelectorAll('[name=rule_ids]').forEach(box => { box.checked = event.target.checked })
  }
})

if (model && !model.disabled) {
  const size = composer.elements.size
  function reflectCapability() {
    const selected = model.selectedOptions[0]
    const allowed = selected.dataset.edit === '1'
    reference.hidden = referenceInput.disabled = !allowed
    if (!allowed && selectedReference) {
      setReference(null)
      showSubmission('')
    }
    const profile = controls()
    const choices = profile.sizes
    sizeButton.disabled = !Object.keys(choices).length && !profile.custom_size
    for (const [name, allowed] of [['quality',profile.qualities],['output_format',profile.formats],['background',profile.backgrounds]]) {
      if (!allowed.includes(composer.elements[name].value)) composer.elements[name].value = 'auto'
    }
    if (Number(composer.elements.quantity.value) > profile.max_images) composer.elements.quantity.value = '1'
    document.querySelector('#choose-options').textContent = uiText("参数 · ") + composer.elements.quantity.value + uiText(" 张")
    if (!Object.values(choices).some(group => Object.values(group).includes(size.value))) {
      size.value = 'auto'
      sizeButton.textContent = uiText("尺寸 · 自动")
    }
  }
  model.addEventListener('change', reflectCapability)
  referenceInput.addEventListener('change', () => {
    const file = referenceInput.files[0]
    if (!file) return
    if (file.size > 8 * 1024 * 1024) {
      setReference(null)
      showSubmission(uiText("参考图不能超过 8 MB。"), true)
      return
    }
    const selection = {file, preview: URL.createObjectURL(file)}
    setReference(selection)
    uploadReference(selection).catch(error => {
      if (selectedReference === selection) showSubmission(error.message, true)
    })
  })
  referenceSelection.querySelector('button').addEventListener('click', () => {
    setReference(null)
    showSubmission('')
    referenceInput.focus()
  })
  sizeButton.addEventListener('click', () => {
    const profile = controls()
    const choices = profile.sizes
    const panel = element('div', 'size-options')
    const current = Object.entries(choices).find(([, values]) => Object.values(values).includes(size.value))
    let level = current?.[0] || Object.keys(choices)[0]
    const levels = element('div', 'segmented')
    const ratios = element('div', 'ratio-grid')
    function select(value, label) {
      size.value = value
      sizeButton.textContent = label
      dialog.close()
    }
    function draw() {
      levels.replaceChildren()
      ratios.replaceChildren()
      for (const available of Object.keys(choices)) {
        const button = element('button', '', available)
        const pricing = selectedPricing()
        if (pricing.mode === 'image') {
        const amount = pricing.resolution_rates[available] ?? pricing.image_rate
        button.title = displayPrice(amount, pricing.currency) + uiText(" / 张")
        button.append(element('small', '', button.title))
        }
        button.setAttribute('aria-pressed', String(level === available))
        button.onclick = () => { level = available; draw(); levels.querySelector('[aria-pressed="true"]').focus() }
        levels.append(button)
      }
      const ratioNames = {'1:1':uiText("方形"),'4:3':uiText("横图"),'3:2':uiText("横向"),'16:9':uiText("宽屏"),'3:4':uiText("竖图"),'2:3':uiText("竖向"),
        '9:16':uiText("长竖图"),'4:5':uiText("竖图"),'5:4':uiText("横图"),'21:9':uiText("超宽屏"),'1:4':uiText("长竖图"),'4:1':uiText("超宽屏"),'1:8':uiText("长竖图"),'8:1':uiText("超宽屏")}
      for (const [ratio, name] of Object.entries(ratioNames)) {
        const value = choices[level]?.[ratio]
        if (!value) continue
        const label = ratio + ' · ' + name
        const button = element('button', 'ratio-option')
        button.setAttribute('aria-pressed', String(size.value === value))
        const shape = element('span', 'ratio-shape')
        shape.dataset.ratio = ratio
        button.append(shape, element('strong', '', label))
        const pricing = selectedPricing()
        if (pricing.mode === 'image') {
          const amount = pricing.resolution_rates[level] ?? pricing.image_rate
          button.append(element('small', '', displayPrice(amount, pricing.currency) + uiText(" / 张")))
        }
        if (value.includes('x')) button.append(element('small', '', value.replace('x', ' × ')))
        button.onclick = () => select(value, level + ' · ' + ratio)
        ratios.append(button)
      }
    }
    const automatic = element('button', 'button secondary', uiText("使用渠道默认尺寸"))
    const pricing = selectedPricing()
    if (pricing.mode === 'image') {
      const tier = pricing.default_tier
      const amount = tier ? (pricing.resolution_rates[tier] ?? pricing.image_rate) : pricing.image_rate
      const label = tier && pricing.resolution_rates[tier] !== undefined ? tier : uiText("默认")
      automatic.textContent += ' · ' + label + ' ' + displayPrice(amount, pricing.currency) + uiText(" / 张")
    }
    automatic.onclick = () => select('auto', uiText("尺寸 · 自动"))
    if (Object.keys(choices).length) panel.append(levels, ratios)
    if (profile.custom_size) {
      const custom = element('form','custom-size')
      const fields = []
      for (const label of [uiText("宽度（像素）"),uiText("高度（像素）")]) {
        const box = element('label','',label)
        const field = element('input')
        field.type = 'number'; field.min = '16'; field.max = '3840'; field.step = '16'; field.required = true
        box.append(field); fields.push(field); custom.append(box)
      }
      const apply = element('button','button secondary',uiText("应用自定义尺寸"))
      const message = element('p','subtle'); message.setAttribute('role','status')
      custom.append(apply,message)
      custom.addEventListener('submit',event=>{
        event.preventDefault()
        const [w,h] = fields.map(field=>Number(field.value))
        if (w*h < 655360 || w*h > 8294400 || Math.max(w,h) > 3*Math.min(w,h)) {
          message.textContent = uiText("总像素须为 655360–8294400，宽高比须在 1:3 到 3:1 之间。")
          return
        }
        select(w+'x'+h,w+' × '+h)
      })
      panel.append(custom)
    }
    panel.append(automatic)
    draw()
    openDialog(uiText("选择尺寸"), panel)
  })
  reflectCapability()
}

async function discover(button) {
  const form = button.form
  const field = form.elements.model
  const bulkField = form.elements.bulk_models
  const data = new FormData()
  for (const name of ['csrf', 'id', 'protocol', 'base_url', 'auth', 'api_key', 'endpoint_models', 'reuse_id']) data.set(name, form.elements[name].value)
  const panel = element('div', 'model-picker')
  const status = element('p', 'subtle', uiText("正在读取上游模型列表…"))
  status.setAttribute('role','status')
  const progress = element('span', 'spinner')
  status.prepend(progress)
  panel.append(status)
  openDialog(uiText("选择生图模型"), panel)
  button.disabled = true
  const refreshButton = element('button','button secondary',uiText("刷新模型列表"))
  refreshButton.type = 'button'
  panel.append(refreshButton)
  try {
    const response = await fetch(button.dataset.models, { method:'POST', body:data, credentials:'same-origin' })
    const result = await response.json()
    if (!response.ok) throw new Error(result.error || uiText("读取失败"))
    const search = element('input', '')
    search.type = 'search'
    search.placeholder = uiText("搜索模型 ID")
    search.setAttribute('aria-label',uiText("搜索模型"))
    const filter = element('input')
    filter.type = 'checkbox'
    filter.checked = result.models.some(item => item.image)
    const label = element('label','check',uiText(" 仅显示可能支持生图的模型"))
    label.prepend(filter)
    const list = element('div','model-results')
    const selected = new Set()
    function populate() {
      const term = search.value.toLowerCase().trim()
      const filtered = result.models.filter(item => (!filter.checked || item.image) && item.id.toLowerCase().includes(term))
      list.replaceChildren()
      for (const item of filtered.slice(0, 100)) {
        const option = element('label','model-option')
        const checkbox = element('input')
        checkbox.type = 'checkbox'
        checkbox.checked = selected.has(item.id)
        checkbox.addEventListener('change',()=>checkbox.checked ? selected.add(item.id) : selected.delete(item.id))
        option.append(checkbox,document.createTextNode(item.id),element('small','',item.image ? uiText("生图候选") : uiText("未确认")))
        list.append(option)
      }
      if (!filtered.length) list.append(element('p','subtle',uiText("没有匹配项，可取消筛选或手动填写模型 ID。")))
      else if (filtered.length > 100) list.append(element('p','subtle',uiText("输入关键词可缩小到前 100 个匹配项。")))
    }
    status.textContent = (result.cached ? uiText("使用已缓存的模型列表。") : uiText("已从上游读取模型列表。"))+uiText(" 模型目录通常不公布全部能力。")
    search.addEventListener('input',populate)
    filter.addEventListener('change',populate)
    const apply = element('button','button primary',uiText("添加所选模型"))
    apply.type = 'button'
    apply.onclick = () => {
      if (!selected.size) { status.textContent=uiText("请先选择一个或多个模型。"); return }
      const models=[...selected]
      field.value=models[0]
      if (form.elements.id.value === '0' && !form.elements.title.value.trim()) form.elements.title.value = models[0]
      bulkField.value=JSON.stringify(models)
      field.dispatchEvent(new Event('input'))
      button.textContent=uiText("已选择 {0} 个模型", [models.length])
      dialog.close()
    }
    refreshButton.onclick=async()=>{
      refreshButton.disabled=true
      const fresh=new FormData(data)
      fresh.set('refresh_models','1')
      try {
        const response=await fetch(button.dataset.models,{method:'POST',body:fresh,credentials:'same-origin'})
        const updated=await response.json()
        if(!response.ok) throw new Error(updated.error||uiText("刷新失败"))
        result.models=updated.models
        status.textContent=uiText("模型列表已刷新。")
        populate()
      } catch(error) { status.textContent=error.message }
      finally { refreshButton.disabled=false }
    }
    panel.append(search,label,list,apply)
    populate()
  } catch (error) {
    status.textContent = error instanceof SyntaxError ? uiText("读取模型失败，请核对服务地址后重试，或手工填写。") : error.message
  } finally { button.disabled = false }
}

for (const button of document.querySelectorAll('[data-models]')) {
  button.addEventListener('click', () => discover(button))
}
for (const form of document.querySelectorAll('[data-channel-form]')) {
  const protocol = form.elements.protocol
  const dims = form.elements.dimensions
  const billing = form.elements.billing
  function updateChannel() {
    for (const option of dims.options) {
      option.disabled = Boolean(option.value && protocol.value !== 'custom' && (
        protocol.value === 'gemini' ? option.value !== 'gemini' : option.value === 'gemini'
      ))
      option.hidden = option.disabled
    }
    if (dims.selectedOptions[0]?.disabled) dims.value = ''
    form.querySelector('[data-rate-image]').hidden = billing.value !== 'image'
    form.querySelector('[data-resolution-rates]').hidden = billing.value !== 'image'
    form.querySelector('[data-rate-tokens]').hidden = billing.value !== 'tokens'
  }
  protocol.addEventListener('change', updateChannel)
  billing.addEventListener('change', updateChannel)
  updateChannel()
}

const bulkForm = document.querySelector('[data-channel-bulk]')
if (bulkForm) {
  const models = [...document.querySelectorAll('.channel-select')]
  const groups = [...document.querySelectorAll('[data-select-group]')].map(input => ({
    input,
    members: [...input.closest('.channel-vendor').querySelectorAll('.channel-select')],
  }))
  const all = bulkForm.querySelector('[data-select-all]')
  const count = bulkForm.querySelector('[data-selection-count]')
  const actions = [...bulkForm.querySelectorAll('button[name="action"]')]
  const toggle = document.querySelector('[data-bulk-toggle]')
  const selectors = document.querySelectorAll('.channel-group-select, .channel-model-select')
  toggle.hidden = false
  toggle.addEventListener('click', () => {
    const open = bulkForm.hidden
    bulkForm.hidden = !open
    selectors.forEach(label => { label.hidden = !open })
    document.body.classList.toggle('bulk-mode', open)
    toggle.setAttribute('aria-expanded', String(open))
    toggle.textContent = open ? uiText("退出批量管理") : uiText("批量管理")
    if (!open) models.forEach(model => { model.checked = false })
    reflectSelection()
  })
  const selections = [{input: all, members: models}, ...groups]
  function reflectSelection() {
    for (const {input, members} of selections) {
      const selected = members.filter(model => model.checked).length
      input.checked = selected === members.length
      input.indeterminate = selected > 0 && selected < members.length
    }
    const selected = models.filter(model => model.checked).length
    count.textContent = selected > 200 ? uiText("每次最多操作 200 个模型") : selected ? uiText("已选 {0} / {1} 个模型", [selected, models.length]) : uiText("尚未选择模型")
    actions.forEach(button => { button.disabled = !selected || selected > 200 })
  }
  for (const {input, members} of selections) {
    if (input === all) input.closest('label').hidden = false
    input.addEventListener('change', () => {
      members.forEach(model => { model.checked = input.checked })
      reflectSelection()
    })
  }
  models.forEach(model => model.addEventListener('change', reflectSelection))
  bulkForm.addEventListener('submit', event => {
    const selected = models.filter(model => model.checked).length
    if (!selected || selected > 200) { event.preventDefault(); return }
    if (event.submitter?.value !== 'delete' || pending?.confirmed) return
    event.preventDefault()
    confirmation.querySelector('p').textContent = uiText("确定删除选中的 {0} 个模型吗？", [selected])
    pending = { form: bulkForm, submitter: event.submitter, confirmed: false }
    confirmation.showModal()
  })
  window.addEventListener('pageshow', reflectSelection)
  reflectSelection()
}
function initializeExampleForms(root) {
  for (const mode of root.querySelectorAll('[data-example-mode]')) {
    const slot = mode.form.querySelector('[data-before-slot]')
    function reflectMode() { slot.hidden = mode.value !== 'edit' }
    mode.addEventListener('change', reflectMode)
    reflectMode()
  }

  for (const form of root.querySelectorAll('form.example-edit, .example-edit form')) {
    for (const input of form.querySelectorAll('input[type="file"][name="before_image"], input[type="file"][name="image"]')) {
      let previewUrl
      input.addEventListener('change', () => {
        const file = input.files[0]
        if (!file) return
        if (previewUrl) URL.revokeObjectURL(previewUrl)
        previewUrl = URL.createObjectURL(file)
        const kind = input.name === 'before_image' ? 'before' : 'after'
        const preview = input.closest('.upload-slot').querySelector(`[data-example-preview="${kind}"] .image-well`)
        const link = element('a', 'preview-link')
        link.href = previewUrl
        link.dataset.preview = ''
        link.dataset.caption = kind === 'before' ? uiText("生成前") : uiText("生成后")
        const image = element('img')
        image.src = previewUrl
        image.alt = kind === 'before' ? uiText("生成前图片预览") : uiText("生成后图片预览")
        link.append(image)
        preview.replaceChildren(link)
      })
      dialog?.addEventListener('close', () => {
        if (previewUrl) URL.revokeObjectURL(previewUrl)
      }, {once:true})
    }
  }
}
initializeExampleForms(document)

const resizeHandle = composer?.querySelector('.composer-resize')
function fitPrompt() {
  prompt.style.height = 'auto'
  prompt.style.height = `${prompt.scrollHeight}px`
}
if (resizeHandle && !prompt.disabled) {
  resizeHandle.hidden = false
  let drag
  function resizePrompt(height) {
    prompt.style.height = `${Math.max(52, Math.min(innerHeight * .55, height))}px`
  }
  prompt.addEventListener('input', fitPrompt)
  window.addEventListener('resize', fitPrompt)
  resizeHandle.addEventListener('pointerdown', event => {
    if (event.button !== 0 || drag) return
    drag = {pointer: event.pointerId, top: event.clientY, height: prompt.offsetHeight}
    resizeHandle.setPointerCapture(event.pointerId)
  })
  resizeHandle.addEventListener('pointermove', event => {
    if (event.pointerId === drag?.pointer) resizePrompt(drag.height + drag.top - event.clientY)
  })
  resizeHandle.addEventListener('lostpointercapture', () => { drag = undefined })
  resizeHandle.addEventListener('keydown', event => {
    if (event.key !== 'ArrowUp' && event.key !== 'ArrowDown') return
    event.preventDefault()
    resizePrompt(prompt.offsetHeight + (event.key === 'ArrowUp' ? 24 : -24))
  })
}

const composerDock = composer?.closest('.composer-wrap')
if (composerDock && 'ResizeObserver' in window) {
  const observer = new ResizeObserver(() => {
    document.body.style.setProperty('--composer-space', `${composerDock.offsetHeight + 32}px`)
  })
  observer.observe(composerDock)
}

const menu = document.querySelector('.menu-button')
const sidebar = document.querySelector('#sidebar')
if (menu && sidebar) {
  const toggle = open => {
    sidebar.classList.toggle('is-open', open)
    menu.setAttribute('aria-expanded', String(open))
  }
  menu.addEventListener('click', () => toggle(menu.getAttribute('aria-expanded') === 'false'))
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape' && !dialog?.open && !confirmation?.open && menu.getAttribute('aria-expanded') === 'true') {
      toggle(false)
      menu.focus()
    }
  })
}

const copy = document.querySelector('#copy-code')
copy?.addEventListener('click', async () => {
  const code = document.querySelector('#registration-code')
  try {
    await navigator.clipboard.writeText(code.textContent.replace(/\s/g, ''))
    copy.textContent = uiText("已复制")
  } catch {
    const selection = window.getSelection()
    const range = document.createRange()
    range.selectNodeContents(code)
    selection.removeAllRanges()
    selection.addRange(range)
    copy.textContent = uiText("请手动复制")
  }
})


const copyRegistrationLink = document.querySelector('#copy-registration-link')
copyRegistrationLink?.addEventListener('click', async () => {
  const link = document.querySelector('#registration-link')
  try {
    await navigator.clipboard.writeText(link.value)
    copyRegistrationLink.textContent = uiText("已复制")
  } catch {
    link.focus()
    link.select()
    copyRegistrationLink.textContent = uiText("请手动复制")
  }
})

const gallery = document.querySelector('[data-job-status]')
if (gallery) {
  const activity = document.querySelector('[data-job-activity]')
  const count = activity.querySelector('[data-active-count]')
  const balance = document.querySelector('[data-account-points]')
  let active = Number(gallery.dataset.active)
  let timer
  let polling = false
  let refreshAgain = false

  function updateCards(html) {
    const fragment = document.createElement('template')
    fragment.innerHTML = html
    const current = gallery.querySelector('.gallery')
    const updated = fragment.content.querySelector('.gallery')
    if (!current || !updated) {
      gallery.replaceChildren(fragment.content)
      return
    }
    const existing = new Map([...current.children].map(card => [card.dataset.jobId, card]))
    let position = current.firstElementChild
    for (const card of [...updated.children]) {
      const previous = existing.get(card.dataset.jobId)
      const same = previous?.isEqualNode(card)
      const next = same ? previous : card
      if (next !== position) {
        if (previous === position) current.replaceChild(next, previous)
        else {
          current.insertBefore(next, position)
          if (previous && !same) previous.remove()
        }
      }
      position = next.nextElementSibling
    }
    while (position) {
      const obsolete = position
      position = position.nextElementSibling
      obsolete.remove()
    }
    const pagination = gallery.querySelector('.pagination')
    const updatedPagination = fragment.content.querySelector('.pagination')
    if (updatedPagination && !pagination) gallery.append(updatedPagination)
    else if (!updatedPagination) pagination?.remove()
    else if (!pagination.isEqualNode(updatedPagination)) pagination.replaceWith(updatedPagination)
  }

  async function poll() {
    window.clearTimeout(timer)
    if (document.hidden) return
    if (polling) { refreshAgain = true; return }
    polling = true
    let delay = 2000
    try {
      const url = new URL(gallery.dataset.jobStatus, location.href)
      url.searchParams.set('revision', gallery.dataset.revision)
      const response = await fetch(url, {headers: {Accept: 'application/json'}, signal: AbortSignal.timeout(8000)})
      if (response.status === 401) {
        active = 0
        showSubmission(uiText("登录已失效，请刷新页面后重新登录。"), true)
        return
      }
      if (!response.ok) throw new Error(uiText("任务状态读取失败"))
      const state = await response.json()
      if (typeof state.html === 'string') updateCards(state.html)
      gallery.dataset.revision = state.revision
      active = state.active
      const label = uiText("{0} 项进行中", [active])
      if (count.textContent !== label) count.textContent = label
      activity.hidden = !active
      if (balance) {
        const points = uiText("{0} 积分", [state.points])
        if (balance.textContent !== points) balance.textContent = points
      }
    } catch {
      delay = 5000
    } finally {
      polling = false
      if (!document.hidden && (refreshAgain || active || delay === 5000)) {
        timer = window.setTimeout(poll, refreshAgain ? 0 : delay)
      }
      refreshAgain = false
    }
  }

  if (active) poll()
  document.addEventListener('visibilitychange', () => { if (!document.hidden) poll() })
  window.addEventListener('pageshow', event => { if (event.persisted) poll() })
  composer.addEventListener('submit', async event => {
    event.preventDefault()
    const button = composer.querySelector('.generate')
    if (button.disabled) return
    const data = new FormData(composer)
    data.delete('image')
    const selection = selectedReference
    const previousLabel = [...button.childNodes]
    storeDraft(prompt.value)
    button.disabled = true
    button.replaceChildren(element('span', 'spinner'), document.createTextNode(uiText("正在提交")))
    try {
      if (selection?.file) {
        data.set('reference_upload', await uploadReference(selection))
      } else if (selection?.job) {
        data.set('reference_job', selection.job)
      }
      showSubmission(uiText("正在提交"))
      const result = await postForm(composer.action, data)
      if (prompt.value === data.get('prompt') && selectedReference === selection) {
        prompt.value = ''
        prompt.dispatchEvent(new Event('input'))
      }
      if (selection && selectedReference === selection) setReference(null)
      showSubmission(result.message)
      poll()
    } catch (error) {
      if (error.name !== 'AbortError') {
        showSubmission(error instanceof TypeError ? uiText("提交结果暂时无法确认，请先检查任务列表。") : error.message, true)
      }
      poll()
    } finally {
      button.replaceChildren(...previousLabel)
      button.disabled = false
    }
  })
}


const optionsButton = document.querySelector('#choose-options')
const qualityNames = {low:uiText("低"),medium:uiText("中"),high:uiText("高"),xhigh:uiText("超高"),max:uiText("最高")}
const bgNames = {opaque:uiText("不透明"),transparent:uiText("透明")}
function controls() {
  return JSON.parse(model.selectedOptions[0]?.dataset.controls || '{}')
}
function selectedPricing() {
  return JSON.parse(model.selectedOptions[0]?.dataset.pricing || '{}')
}
function storeDraft(value) {
  if (!composer) return
  try { localStorage.setItem('studio-draft:' + composer.dataset.draftUser, value) } catch {}
}
if (composer && prompt) {
  const key = 'studio-draft:' + composer.dataset.draftUser
  const url = new URL(location.href)
  try {
    if (url.searchParams.has('submitted')) localStorage.removeItem(key)
    if (composer.dataset.draftPrefill === '1') storeDraft(prompt.value)
    else if (!url.searchParams.has('submitted')) prompt.value = localStorage.getItem(key) || ''
  } catch {}
  if (url.searchParams.has('submitted')) {
    url.searchParams.delete('submitted')
    history.replaceState(null,'',url)
  }
  prompt.addEventListener('input', () => storeDraft(prompt.value))
  if (!prompt.disabled) fitPrompt()
}

function makePicker(select) {
  if (select.dataset.enhanced) return
  select.dataset.enhanced = '1'
  const listButton = element('button','select-trigger')
  listButton.type = 'button'
  listButton.setAttribute('aria-haspopup','dialog')
  const label = select.getAttribute('aria-label') || select.closest('label')?.firstChild?.textContent.trim() || uiText("选择")
  if (select.closest('label') && !select.id) {
    select.id = `picker-${document.querySelectorAll('.select-trigger').length + 1}`
    select.closest('label').htmlFor = select.id
  }
  select.after(listButton)
  select.classList.add('native-select')
  select.tabIndex = -1
  select.addEventListener('invalid', event => {
    event.preventDefault()
    listButton.focus()
    openDialog(label, element('p', 'notice error', select.validationMessage))
  })
  const reflect = () => {
    listButton.textContent = select.selectedOptions[0]?.textContent.trim() || label
    listButton.setAttribute('aria-label',label + ' · ' + listButton.textContent)
    listButton.disabled = select.disabled
  }
  reflect()
  select.addEventListener('change', reflect)
  listButton.addEventListener('click', () => {
    const list = element('div','select-options')
    let group = null
    for (const option of select.options) {
      if (option.disabled || option.hidden) continue
      if (option.parentElement !== select && option.parentElement !== group) {
        group = option.parentElement
        list.append(element('h3','select-group',group.label))
      }
      const item = element('button','select-option',option.textContent.trim())
      item.type = 'button'
      item.setAttribute('aria-pressed',String(option === select.selectedOptions[0]))
      item.onclick = () => {
        select.value = option.value
        select.dispatchEvent(new Event('change',{bubbles:true}))
        reflect()
        dialog.close()
        listButton.focus()
      }
      list.append(item)
    }
    openDialog(label,list)
  })
}
document.querySelectorAll('select[data-picker]').forEach(makePicker)

if (optionsButton && !optionsButton.disabled) {
  optionsButton.addEventListener('click', () => {
    const config = controls()
    const panel = element('form','parameter-grid')
    const fields = [
      ['quantity',uiText("生成数量"),Array.from({length:config.max_images},(_,index) => [String(index+1),(index+1)+uiText(" 张")])],
      ['quality',uiText("画质"),config.qualities.map(key=>[key,qualityNames[key]])],
      ['output_format',uiText("格式"),config.formats.map(key=>[key,key.toUpperCase()])],
      ['background',uiText("背景"),config.backgrounds.map(key=>[key,bgNames[key]])],
    ]
    const inputs = []
    for (const [name,label,values] of fields) {
      if (!values.length) continue
      const box = element('label','',label)
      const input = element('select')
      input.setAttribute('aria-label',label)
      if (name !== 'quantity') values.unshift(['auto',uiText("渠道默认")])
      for (const [value,title] of values) input.add(new Option(title,value))
      input.value = composer.elements[name].value
      box.append(input)
      panel.append(box)
      inputs.push([name,input])
    }
    const save = element('button','button primary',uiText("应用参数"))
    save.type = 'submit'
    panel.append(save)
    panel.addEventListener('submit', event => {
      event.preventDefault()
      for (const [name,input] of inputs) composer.elements[name].value = input.value
      optionsButton.textContent = uiText("参数 · ") + composer.elements.quantity.value + uiText(" 张")
      dialog.close()
    })
    openDialog(uiText("生成参数"),panel)
  })
}

for (const form of document.querySelectorAll('[data-channel-form]')) {
  const protocol = form.elements.protocol
  const block = form.querySelector('[data-endpoint-options]')
  const mappings = JSON.parse(block.dataset.defaults)
  const fields = ['base_url','model','endpoint_generate','endpoint_edit','endpoint_models'].map(key=>form.elements[key])
  function preview() {
    for (const name of ['generate','edit','models']) {
      const input = form.elements['endpoint_'+name]
      const hint = mappings[protocol.value][name]
      input.placeholder = hint || ''
      input.closest('label').hidden = name === 'models' && !hint
      const path = input.value || hint
      const root = form.elements.base_url.value.trim().replace(/\/+$/,'')
      const base = /^\/v\d+(?:beta\d*|alpha\d*)?\//.test(path || '') ? root.replace(/\/v\d+(?:beta\d*|alpha\d*)?$/,'') : root
      block.querySelector('[data-endpoint-preview="'+name+'"]').textContent = root && path ? base + path.replace('{model}',form.elements.model.value || '{model}') : ''
    }
    form.querySelector('[data-batch]').hidden = protocol.value !== 'images'
    if (protocol.value !== 'images') form.elements.batch_mode.value = 'separate'
    form.querySelector('[data-rate-call]').hidden = form.elements.billing.value !== 'call'
    form.querySelector('[data-rate-image]').hidden = form.elements.billing.value !== 'image'
    form.querySelector('[data-resolution-rates]').hidden = form.elements.billing.value !== 'image'
    form.querySelector('[data-rate-tokens]').hidden = form.elements.billing.value !== 'tokens'
  }
  protocol.addEventListener('change',preview)
  form.elements.billing.addEventListener('change',preview)
  fields.forEach(field=>field.addEventListener('input',preview))
  preview()
}

const newChannel = document.querySelector('.channel-new [data-channel-form]')
if (newChannel) {
  function reuseChannel(source, copyModelPaths) {
    const newDetails = newChannel.closest('details')
    const reuse = newChannel.elements.reuse_id
    newChannel.reset()
    reuse.value = source.elements.id.value
    newChannel.elements.bulk_models.value = ''
    newChannel.querySelector('[data-models]').textContent = uiText("获取模型列表")
    for (const name of ['vendor', 'website', 'base_url', 'auth', 'protocol', 'endpoint_models']) {
      newChannel.elements[name].value = source.elements[name].value
    }
    for (const name of ['endpoint_generate', 'endpoint_edit']) {
      const path = source.elements[name].value
      if (copyModelPaths || path.includes('{model}')) newChannel.elements[name].value = path
    }
    newChannel.elements.protocol.dispatchEvent(new Event('change'))
    newChannel.elements.billing.dispatchEvent(new Event('change'))
    const notice = newChannel.querySelector('[data-reuse-notice]')
    notice.textContent = uiText("已引用「{0}」的连接。选择模型或填写模型 ID 后即可保存。", [source.elements.vendor.value || uiText("其他渠道")])
    notice.hidden = false
    newDetails.open = true
    newChannel.elements.model.focus()
  }
  for (const button of document.querySelectorAll('[data-add-vendor-model], [data-clone-channel]')) {
    button.addEventListener('click', () => {
      if (button.form) {
        reuseChannel(button.form, true)
        return
      }
      const sources = [...button.closest('.channel-vendor').querySelectorAll('[data-channel-form]')]
      if (sources.length === 1) {
        reuseChannel(sources[0], false)
        return
      }
      const options = element('div', 'select-options')
      for (const source of sources) {
        const protocol = source.elements.protocol.selectedOptions[0].textContent.trim()
        const option = element('button', 'select-option', `${source.elements.title.value} · ${protocol}`)
        option.type = 'button'
        option.addEventListener('click', () => {
          dialog.close()
          reuseChannel(source, false)
        })
        options.append(option)
      }
      openDialog(uiText("选择要复用的连接"), options)
    })
  }
}

const report = document.querySelector('[data-chart]')
if (report) {
  const data = JSON.parse(report.dataset.chart)
  const canvas = report.querySelector('canvas')
  const metric = report.querySelector('[data-chart-metric]')
  const modelFilter = report.querySelector('.chart-model-filter')
  const layout = report.querySelector('[data-chart-layout]')
  const caption = report.querySelector('[data-chart-caption]')
  const colors=['#5579ea','#35a879','#e79b42','#a36bd1','#df6475','#36a7b7','#8a9b43','#d36a9f']
  const series = new Map([...modelFilter.querySelectorAll('input')].map((input, index) => {
    const color = colors[index % colors.length]
    input.parentElement.style.setProperty('--series-color', color)
    return [input.value, {color, label: input.parentElement.textContent.trim()}]
  }))
  function paint() {
    const width = canvas.clientWidth
    if (!width) return
    const height = 220
    const scale = window.devicePixelRatio || 1
    canvas.width = Math.round(width * scale)
    canvas.height = height * scale
    const ctx = canvas.getContext('2d')
    ctx.scale(scale,scale)
    const keys = [...modelFilter.querySelectorAll('input:checked')].map(option => option.value)
    const total = data.reduce((sum, point) => sum + keys.reduce((daily, key) => daily + (point.models[key]?.[metric.value] || 0), 0), 0)
    const values=data.map(point=>layout.value==='stacked' ? keys.reduce((sum,key)=>sum+(point.models[key]?.[metric.value]||0),0) : Math.max(0,...keys.map(key=>point.models[key]?.[metric.value]||0)))
    const maximum = Math.max(1,...values)
    const ticks = metric.value === 'images' && maximum < 4 ? maximum : 4
    const peak = metric.value === 'images' && maximum >= 4 ? Math.ceil(maximum / ticks) * ticks : maximum
    const step = (width-62) / Math.max(1,values.length)
    const format = value => metric.value === 'images' ? Math.round(value).toString() : (value/1000000).toLocaleString('zh-CN',{maximumFractionDigits:6})
    ctx.font = '11px sans-serif'
    for (let mark=0;mark<=ticks;mark++) {
      const y = 181 - mark*152/ticks
      ctx.fillStyle = '#657084'
      ctx.fillText(format(peak*mark/ticks),2,y+3)
      ctx.fillStyle = '#e7ebf4'
      ctx.fillRect(54,y,width-60,1)
    }
    data.forEach((point,index) => {
      const barWidth=Math.min(36,Math.max(1,(step-4)/Math.max(1,keys.length)))
      let stackedHeight=0
      keys.forEach((key,seriesIndex)=>{
        const value=point.models[key]?.[metric.value]||0
        const barHeight=value/peak*152
        ctx.fillStyle = series.get(key).color
        const x=55+index*step+(layout.value==='stacked'?Math.max(0,(step-barWidth)/2):seriesIndex*barWidth)
        const y=layout.value==='stacked' ? 181-stackedHeight-barHeight : 181-barHeight
        ctx.fillRect(x,y,Math.max(1,barWidth-2),barHeight)
        if(layout.value==='stacked') stackedHeight+=barHeight
      })
    })
    const labels = Math.max(1,Math.ceil(data.length/Math.max(2,Math.floor(width/72))))
    ctx.fillStyle = '#657084'
    data.forEach((day,index)=>{if(index % labels === 0) ctx.fillText(day.day.slice(5),55+index*step,204)})
    caption.textContent = data.length ? uiText("{0} 至 {1} · 合计 {2}", [data[0].day, data.at(-1).day, format(total)]) : uiText("暂无统计数据")
    if (keys.length) caption.textContent += ' · ' + keys.map(key => series.get(key).label).join('、')
    else if (series.size) caption.textContent += uiText(" · 未选择模型")
  }
  for(const control of [metric,modelFilter,layout]) control.addEventListener('change',paint)
  new ResizeObserver(paint).observe(canvas)
  paint()
}

