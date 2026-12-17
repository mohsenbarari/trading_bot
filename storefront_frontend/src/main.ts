import { createApp } from 'vue'
import 'vazirmatn/Vazirmatn-Variable-font-face.css'
import './styles/main.css'
import App from './App.vue'
import { registerStorefrontServiceWorker, useStorefrontPwaInstall } from './utils/pwaInstall'

useStorefrontPwaInstall()
void registerStorefrontServiceWorker()

createApp(App).mount('#app')
