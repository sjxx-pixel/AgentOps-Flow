import { createApp } from 'vue'
import { createPinia } from 'pinia'
import {
  ElAlert, ElButton, ElCheckbox, ElConfigProvider, ElDialog, ElDrawer,
  ElDropdown, ElDropdownItem, ElDropdownMenu, ElEmpty,
  ElInput, ElInputNumber, ElLoading, ElOption, ElOptionGroup, ElRadio, ElRadioButton,
  ElRadioGroup, ElSelect, ElSwitch, ElTable, ElTableColumn, ElTabPane, ElTabs, ElTag,
} from 'element-plus'
import 'element-plus/dist/index.css'
import 'element-plus/theme-chalk/dark/css-vars.css'
import './style.css'
import App from './App.vue'
import { makeRouter } from './router'

const pinia = createPinia()
const app = createApp(App).use(pinia).use(makeRouter(pinia))
for (const component of [
  ElAlert, ElButton, ElCheckbox, ElConfigProvider, ElDialog, ElDrawer,
  ElDropdown, ElDropdownItem, ElDropdownMenu, ElEmpty,
  ElInput, ElInputNumber, ElOption, ElOptionGroup, ElRadio, ElRadioButton,
  ElRadioGroup, ElSelect, ElSwitch, ElTable, ElTableColumn, ElTabPane, ElTabs, ElTag,
]) app.component(component.name!, component)
app.directive('loading', ElLoading.directive)
app.mount('#app')
