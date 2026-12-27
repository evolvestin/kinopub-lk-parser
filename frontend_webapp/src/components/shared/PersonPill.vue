<template>
  <div class="person-pill" @click="openPerson">
    <PersonAvatar 
      :photo-url="person.photo_url" 
      :fallback-url="person.fallback_photo_url"
      :name="person.name"
    />
    <div class="person-caption">
      <div class="person-name">{{ person.name }}</div>
      <span v-if="person.confirmed_episode_count != null" class="episode-count"
            :aria-label="`Участие в эпизодах: ${person.confirmed_episode_count}`"
            :title="`Участие в эпизодах: ${person.confirmed_episode_count}`">
        <svg viewBox="0 0 16 16" width="12" height="12" fill="none" aria-hidden="true">
          <rect x="4" y="5" width="10" height="8" rx="1.5" stroke="currentColor" stroke-width="1.4" />
          <path d="M2 10V4a2 2 0 0 1 2-2h7" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" />
        </svg>
        {{ person.confirmed_episode_count }}
      </span>
    </div>
  </div>
</template>

<script setup>
import { useUIStore } from '../../stores/uiStore'
import PersonAvatar from './PersonAvatar.vue'

const props = defineProps({
  person: { type: Object, required: true }
})

const uiStore = useUIStore()
const openPerson = () => uiStore.openLayer('person', props.person.id)
</script>

<style scoped>
.person-caption {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 4px;
}
.episode-count {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 7px;
  border: 1px solid var(--border);
  border-radius: 999px;
  color: var(--text-muted);
  background: var(--bg-input);
  font-size: 11px;
  font-weight: 700;
  line-height: 16px;
}
</style>
