'use strict'
const uiCatalog = JSON.parse(document.querySelector('#ui-catalog')?.textContent || '{}')
function uiText(key, values = []) {
  const text = document.documentElement.lang === 'en' ? (uiCatalog[key] || key) : key
  return text.replace(/\{(\d+)\}/g, (match, index) => values[Number(index)] === undefined ? match : String(values[Number(index)]))
}
