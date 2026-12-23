<template>
  <div class="card hoverable anim-item">
    <div class="label" style="justify-content: space-between; padding: 0 0 12px 0;">
      <div style="display: flex; align-items: center; gap: 8px;">
        <div class="icon" :style="{ color: iconColor }" v-html="icon"></div>{{ title }}
      </div>
      <div class="view-toggle" style="margin-bottom: 0; scale: 0.8; transform-origin: right;">
        <button class="vt-btn" :class="{ active: activeTab === 'series' }" @click="activeTab = 'series'">Сериалы</button>
        <button class="vt-btn" :class="{ active: activeTab === 'others' }" @click="activeTab = 'others'">Фильмы</button>
      </div>
    </div>

    <div v-if="currentItems.length">
      <div 
        v-for="(item, idx) in currentItems" 
        :key="item.id || idx" 
        class="li li-clickable clickable"
        @click="openItemHistory(item, idx)"
      >
        <div class="li-l">
          <span class="li-rank">{{ idx + 1 }}</span>
          
          <PersonAvatar 
            :photo-url="item.photo_url" 
            :fallback-url="item.fallback_photo_url"
            :name="item.name"
            style="width:60px; height:60px;"
          />

          <div style="min-width: 0;">
            <div class="li-name">{{ item.name }}</div>
            <div class="li-sub" v-if="item.sub">{{ item.sub }}</div>
          </div>
        </div>
        <span class="li-r" style="color: var(--info)">{{ item.count }} {{ item.count_unit === 'episodes' ? 'эп.' : plural(item.count, unitForms) }}</span>
      </div>
    </div>
    <div v-else class="empty" style="padding: 20px 0;"><div class="icon" v-html="icons.dash"></div>Нет данных</div>
    <div v-if="currentItems[0]?.count_unit === 'episodes'" class="li-sub">
      Подтверждённые эпизоды участия в сериалах из истории
    </div>
  </div>
</template>

<script setup>
import { ref, computed } from 'vue'
import { icons } from '../../utils/icons'
import { plural } from '../../utils/helpers'
import { useUIStore } from '../../stores/uiStore'
import PersonAvatar from '../shared/PersonAvatar.vue'

const props = defineProps({
  category: { type: String, required: true },
  title: { type: String, required: true },
  icon: { type: String, required: true },
  iconColor: { type: String, default: 'var(--accent)' },
  data: { type: Object, required: true },
  unitForms: { type: Array, default: () => ['просмотр', 'просмотра', 'просмотров'] }
})

const uiStore = useUIStore()
const activeTab = ref('series')
const currentItems = computed(() => props.data[activeTab.value] || [])

const openItemHistory = (item, index) => {
    if (item.count_unit === 'episodes') {
        uiStore.openLayer('person', item.id)
        return
    }
    uiStore.openLayer('history', 'filter', {
        key: `${props.category}_${activeTab.value}`,
        idx: index,
        name: item.name,
        title: item.name
    })
}
</script>
