<template>
  <div class="layer-content" :aria-busy="!hasShowData">
    <div class="layer-header">
       <button class="tab clickable" @click="uiStore.popLayer">
         <span v-html="icons.chevron_left"></span> Назад
       </button>
       <div class="layer-title-main" :class="{ 'is-loading': !hasShowData }">{{ show.title }}</div>
    </div>

    <div class="hero-container show-details-hero">
      <div class="hero-bg" :style="{ backgroundImage: (activeBg && !isPosterBroken) ? `url(${activeBg})` : 'none' }"></div>
      <div class="hero-gradient"></div>
      
      <div class="show-hero-controls">
        <div class="show-poster-frame-inner">
          <img v-if="activePoster && !isPosterBroken" :src="activePoster" class="hero-poster" :class="{ 'is-loading': isPosterLoading }" style="margin: 0;" alt="poster" @load="validatePoster" @error="handlePosterError">
          <div v-else class="hero-poster is-blank" aria-hidden="true"></div>
          
          <div class="grid-badges" style="position: absolute; top: 12px; left: 12px; right: auto; align-items: flex-start; z-index: 10;">
            <span v-if="currentPersonalRating" class="rating-badge" :class="getRatingClass(currentPersonalRating)" style="font-size: 20px; padding: 4px 10px; border-radius: 10px; gap: 5px; display: inline-flex; align-items: center; font-weight: 800; text-shadow: none;">
              <span v-html="icons.star" style="font-size: 20px; display: inline-flex; align-items: center;"></span>{{ currentPersonalRating }}
            </span>
          </div>

        </div>

        <div v-if="posterOptions.length > 1" class="poster-switcher" role="group" aria-label="Выбор постера">
          <button
            v-for="(poster, index) in posterOptions"
            :key="`${poster.source}-${poster.variant}-${index}`"
            type="button"
            class="poster-dot"
            :class="{ active: activePosterIndex === index }"
            :aria-label="`Постер: ${posterLabel(poster)}`"
            :aria-current="activePosterIndex === index ? 'true' : undefined"
            @click="selectPoster(index)"
          ></button>
        </div>

        <button class="detail-wishlist-btn anim-item" :disabled="!hasShowData" style="position: relative; animation-delay: 0s;" @click="openWishlistModal">
          <span v-html="icons.bookmark_plus"></span>
          <div v-if="showWishlistGuide" class="guide-tooltip-left wishlist-guide">В избранное</div>
        </button>
        <button class="detail-add-view-btn anim-item" :disabled="!hasShowData" style="position: relative; animation-delay: 0.1s;" @click="openAddView()">
          <span v-html="icons.eye"></span>
          <div v-if="showViewGuide" class="guide-tooltip-left view-guide">Отметить просмотр</div>
        </button>
        <button class="detail-rate-btn anim-item" :disabled="!hasShowData" style="position: relative; animation-delay: 0.2s;" @click="openRating">
          <span v-html="icons.star"></span>
          <div v-if="showRateGuide" class="guide-tooltip-left rate-guide">Поставить оценку</div>
        </button>
      </div>
    </div>

    <div class="show-info">
      <div class="show-title" :class="{ 'is-loading': !hasShowData }">{{ show.title }}</div>
      <div class="show-orig" v-if="show.original_title !== show.title">{{ show.original_title }}</div>
      
      <div class="show-meta-tags loading-countries" :class="{ 'is-loading': !hasShowData }">
        <div v-for="c in show.countries" :key="c.id" class="sm-tag clickable" @click="uiStore.openLayer('country', c.id)">
          {{ c.emoji }} {{ c.name }}
        </div>
      </div>

      <div class="show-meta-tags loading-facts" :class="{ 'is-loading': !hasShowData }">
        <div v-if="show.year" class="sm-tag clickable" @click="uiStore.openLayer('year', show.year)">{{ show.year }}</div>
        <div v-if="show.type" class="sm-tag clickable" style="color:var(--info)" @click="uiStore.openLayer('show_type', show.type)">{{ showTypeRu }}</div>
        <div v-if="show.is_3d" class="sm-tag" style="color:var(--accent); border-color:var(--accent);">3D-копия</div>
        <div v-if="shouldShowStatus" class="sm-tag clickable" @click="uiStore.openLayer('status', show.status)">{{ showStatusRu }}</div>
      </div>

      <div class="show-meta-tags loading-ratings" :class="{ 'is-loading': !hasShowData }">
        <div v-if="show.kinopoisk_rating" class="sm-tag clickable" style="background:rgba(241, 90, 36, 0.15); color:#f15a24; border:none" @click="openRatingsDetails('kp')">KP {{ show.kinopoisk_rating }}</div>
        <div v-if="show.imdb_rating" class="sm-tag clickable" style="background:rgba(245, 197, 24, 0.15); color:#f5c518; border:none" @click="openRatingsDetails('imdb')">IMDb {{ show.imdb_rating }}</div>
        <div v-if="show.internal_rating" class="sm-tag clickable" style="background:var(--accent-dim); color:var(--accent); border:none" @click="openRatingsDetails('lr')">★ {{ show.internal_rating.toFixed(1) }}</div>
      </div>

      <div v-if="lastViewDisplay" style="display: flex; justify-content: center; margin-top: 12px; margin-bottom: 4px; animation: fadeInUp 0.5s ease-out 0.35s both;">
        <div class="clickable" style="display: inline-flex; align-items: center; gap: 6px; font-size: 12px; font-weight: 600; color: var(--text-muted); background: var(--bg-input); padding: 6px 16px; border-radius: 100px; transition: all 0.2s;" @click="openShowHistory">
          <span v-html="icons.clock" style="display: flex; width: 14px; height: 14px; opacity: 0.8;"></span> 
          Последний просмотр: <span style="color: var(--text-primary); font-weight: 800;">{{ lastViewDisplay }}</span>
        </div>
      </div>
    </div>

    <div class="plot-box" v-if="!hasShowData || show.plot" :class="{ 'is-loading': !hasShowData }" style="margin-top: 20px;">
      <span v-if="!hasShowData" class="plot-skeleton-lines" aria-hidden="true"></span>
      <template v-else>{{ show.plot }}</template>
    </div>

    <div v-if="hasShowData && !isSeries" style="margin-bottom: 24px; animation: fadeInUp 0.5s ease-out 0.5s both;">
      <div class="label" style="justify-content: space-between; align-items: center;">
        <div style="display:flex; align-items:center; gap:8px;">
          <div class="icon" style="color:var(--info)" v-html="icons.film"></div> Информация
        </div>
      </div>
      
      <div v-if="show.total_duration || lastViewDisplay" style="padding: 0 20px;">
        <div class="ep-badge clickable" 
             :class="{ 'watched': isAllEpisodesWatched }"
             @click="handleMovieBlockClick"
             style="display: flex; flex-direction: row; justify-content: space-between; padding: 14px 18px; align-items: center; min-height: 58px; width: 100%; cursor: pointer; border-radius: 16px; background: var(--bg-card); border: 1px solid var(--border); box-shadow: var(--shadow-sm); transition: all 0.2s ease;">
          <div style="display: flex; align-items: center; gap: 12px;">
            <div style="display: flex; flex-direction: column; align-items: flex-start; gap: 4px;">
              <div v-if="show.total_duration" class="ep-dur" style="font-size: 15px; font-weight: 800; color: var(--text-primary); display: flex; align-items: center; gap: 6px;">
                <span v-html="icons.time" style="width: 18px; height: 18px; color: var(--info); display: flex; align-items: center;"></span>
                {{ formatEpisodeDuration(show.total_duration) }}
              </div>
              <div v-else style="font-size: 14px; font-weight: 700; color: var(--text-secondary);">Информация о фильме</div>
            </div>
          </div>
          <div style="display: flex; align-items: center; gap: 12px;">
             <div v-if="isAllEpisodesWatched" style="font-size: 11px; font-weight: 800; text-transform: uppercase; color: var(--accent); display: flex; align-items: center; gap: 4px; background: var(--accent-dim); padding: 4px 10px; border-radius: 8px; border: 1px solid rgba(46, 204, 113, 0.2);">
                <span v-html="icons.check" style="width: 14px; height: 14px; display: flex; align-items: center;"></span> Просмотрено
             </div>
             <div v-else style="font-size: 11px; font-weight: 800; text-transform: uppercase; color: var(--text-muted); display: flex; align-items: center; gap: 4px; background: var(--bg-input); padding: 4px 10px; border-radius: 8px; border: 1px solid var(--border);">
                <span v-html="icons.eye" style="width: 14px; height: 14px; display: flex; align-items: center; opacity: 0.5;"></span> Просмотрено?
             </div>

             <div v-if="viewerRating" class="ep-rating clickable" style="font-size: 12px; padding: 4px 8px; border-radius: 8px; cursor: pointer; display: flex; align-items: center; gap: 4px; background: rgba(0,0,0,0.2);" @click.stop="openRating">
                <span v-html="icons.star" style="color: #f1c40f; width: 12px; height: 12px; display: flex; align-items: center;"></span>
                {{ viewerRating }}
             </div>
          </div>
        </div>
      </div>
    </div>

    <div v-if="seasonsData.length > 0" style="margin-bottom: 24px; animation: fadeInUp 0.5s ease-out 0.5s both;">
      <div class="label" style="justify-content: space-between; align-items: center;">
        <div style="display:flex; align-items:center; gap:8px;">
            <div class="icon" style="color:var(--info)" v-html="icons.list"></div> Эпизоды
        </div>
        <div style="display:flex; align-items:center; gap:8px;">
          <button v-if="!statsStore.isShared" class="sm-tag clickable" @click="toggleMute" style="display: flex; align-items: center; gap: 6px; font-size: 11px; font-weight: 800; padding: 4px 10px; border-radius: 12px; text-transform: uppercase; border: 1px solid; outline: none;" :style="isMuted ? 'color: var(--danger); background: rgba(231, 76, 60, 0.1); border-color: var(--danger);' : 'color: var(--text-muted); background: var(--bg-input); border-color: var(--border);'">
            <span v-html="isMuted ? icons.bell_off : icons.bell" style="width: 14px; height: 14px; display: flex; align-items: center;"></span>
            <span>{{ isMuted ? 'Выкл' : 'Вкл' }}</span>
          </button>
          <div v-if="show.total_duration" 
               :style="isAllEpisodesWatched ? 'color:var(--accent); background:var(--accent-dim); border-color:var(--accent);' : 'color:var(--text-muted); background:var(--bg-input); border-color:var(--border);'"
               style="display:flex; align-items:center; gap:6px; font-size:11px; font-weight:800; padding:4px 10px; border-radius:12px; border: 1px solid; text-transform: uppercase;">
            <span v-html="isAllEpisodesWatched ? icons.check : icons.time" style="width:14px; height:14px; opacity:0.7; display:flex; align-items:center;"></span>
            Всего: {{ formatEpisodeDuration(show.total_duration) }}
          </div>
          <div v-if="activeSeasonTotalDuration" 
               :style="isActiveSeasonFullyWatched ? 'color:var(--accent); background:var(--accent-dim); border-color:var(--accent);' : 'color:var(--text-muted); background:var(--bg-input); border-color:var(--border);'"
               style="display:flex; align-items:center; gap:6px; font-size:11px; font-weight:800; padding:4px 10px; border-radius:12px; border: 1px solid; text-transform: uppercase;">
            <span v-html="isActiveSeasonFullyWatched ? icons.check : icons.time" style="width:14px; height:14px; opacity:0.7; display:flex; align-items:center;"></span>
            Сезон: {{ activeSeasonTotalDuration }}
          </div>
        </div>
      </div>

      <div v-if="showMuteGuide && !statsStore.isShared" class="onboarding-inline-banner" style="margin: 0 20px 12px 20px; animation: fadeInUp 0.5s ease-out 0.4s both;">
        <div class="o-icon">🔔</div>
        <div class="o-content" style="text-align: left;">
          <div class="o-title">Управление уведомлениями</div>
          <div class="o-text">Вы можете выключить или включить уведомления о выходе новых серий кнопкой (🔔 / 🔕) в шапке этого блока. Уведомления отправляются только по шоу из вашего Избранного или истории просмотров.</div>
        </div>
        <button class="o-close" @click="uiStore.dismissHint('mute_guide')">×</button>
      </div>
      
      <div v-if="seasonsData.length > 1" class="h-scroll-container" style="padding-bottom: 16px; gap: 8px;">
        <button 
          v-for="s in seasonsData" 
          :key="s.season_number"
          class="sm-tag clickable"
          :style="getSeasonButtonStyle(s)"
          @click="activeSeasonStr = s.season_number"
          style="border-radius: 12px; font-size: 14px; padding: 6px 14px; white-space: nowrap; outline: none; display: flex; align-items: center; gap: 4px;"
        >
          <span v-if="isSeasonFullyWatched(s)" v-html="icons.check" style="width: 14px; height: 14px; display: flex; align-items: center;"></span>
          Сезон {{ s.season_number }}
        </button>
      </div>

      <div style="padding: 0 20px; display: grid; grid-template-columns: repeat(auto-fill, minmax(64px, 1fr)); gap: 10px;">
        <div v-for="ep in activeSeasonEpisodes" :key="ep.episode_number" 
             class="ep-badge ep-grid-btn" 
             :class="{ 'watched': ep.watched }"
             @click="ep.watched ? openEpisodeModal(ep) : openAddView(activeSeasonStr, ep.episode_number)">
          <div class="ep-num">E{{ ep.episode_number }}</div>
          <div v-if="ep.duration" class="ep-dur">{{ Math.round(ep.duration / 60) }}м</div>
          <div v-if="ep.rating" class="ep-rating"><span v-html="icons.star"></span>{{ ep.rating }}</div>
        </div>
      </div>
    </div>

    <div v-if="show.genres?.length" style="margin-bottom: 24px; animation: fadeInUp 0.5s ease-out 0.6s both;">
      <div class="label">
        <div class="icon" style="color:var(--info)" v-html="icons.star"></div> Жанры
      </div>
      <div class="h-scroll-container" style="padding-bottom: 30px;">
        <div v-for="g in show.genres" :key="g.id" class="genre-pill" @click="uiStore.openLayer('genre', g.id)">
          {{ g.name }}
        </div>
      </div>
    </div>
    
    <template v-for="(group, idx) in show.crew" :key="group.profession">
      <div :style="{ animation: `fadeInUp 0.5s ease-out ${0.7 + idx * 0.1}s both` }">
        <div class="label">{{ group.profession }}</div>
        <div class="h-scroll-container">
           <PersonPill v-for="person in group.persons" :key="person.id" :person="person" />
        </div>
      </div>
    </template>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, watch, nextTick } from 'vue'
import { useRouter } from 'vue-router'
import { useApi } from '../../composables/useApi'
import { useUIStore } from '../../stores/uiStore'
import { useStatsStore } from '../../stores/useStatsStore'
import { icons } from '../../utils/icons'
import { getRatingClass, isImageBroken, markImageAsBroken } from '../../utils/helpers'
import { isSeriesType, showTypeRu as formatShowTypeRu } from '../../utils/showTypes'
import PersonPill from '../shared/PersonPill.vue'

const props = defineProps({ showId: [String, Number], demoMode: { type: Boolean, default: false } })
const api = useApi()
const uiStore = useUIStore()
const statsStore = useStatsStore()
const router = useRouter()

const show = ref({
  title: '', original_title: '', countries: [], year: null, type: '', is_3d: false,
  status: '', kinopoisk_rating: null, imdb_rating: null, internal_rating: null,
  plot: '', total_duration: null, genres: [], crew: []
})
const hasShowData = ref(false)
const activePoster = ref('')
const activeBg = ref('')
const activePosterIndex = ref(0)
const activeSeasonStr = ref(null)
const isMuted = ref(false)
const hasAnyMuted = ref(false)
const demoSeasons = ref([])

const isPosterBroken = ref(false)
const isPosterLoading = ref(false)
const lastGoodPoster = ref({ url: '', background: '', index: 0 })
let requestedFullPosterUrl = ''
let posterSelectionRequest = 0
const posterLoads = new Map()

const posterPreviewUrl = computed(() => {
  if (props.demoMode) return ''
  return uiStore.showPosterPreviews[String(props.showId)] || ''
})

// Initialize the poster in setup so the first render uses the preview already
// shown by the clicked card; the content tree itself never swaps to a skeleton.
activePoster.value = posterPreviewUrl.value

watch(() => activePoster.value, (newUrl) => {
  if (newUrl) {
    isPosterBroken.value = isImageBroken(newUrl)
  } else {
    isPosterBroken.value = false
  }
}, { immediate: true })

const validatePoster = (e) => {
  if (e.target.naturalWidth === 208 && e.target.naturalHeight === 304) {
    handlePosterError(e)
    return
  }
  if (e.target.getAttribute('src') !== activePoster.value) return
  isPosterLoading.value = false
  if (activePoster.value !== posterPreviewUrl.value) activeBg.value = activePoster.value
  lastGoodPoster.value = {
    url: activePoster.value,
    background: activeBg.value,
    index: activePosterIndex.value
  }
}

const restoreLastGoodPoster = () => {
  const previous = lastGoodPoster.value
  activePosterIndex.value = previous.index
  activePoster.value = previous.url && !isImageBroken(previous.url) ? previous.url : ''
  activeBg.value = previous.background
  isPosterLoading.value = false
  isPosterBroken.value = false
}

const handlePosterError = (event) => {
  const failedUrl = event?.target?.getAttribute('src') || activePoster.value
  if (failedUrl !== activePoster.value) return
  const isMissingPoster = event?.target?.naturalWidth === 208 && event?.target?.naturalHeight === 304
  if (isMissingPoster) markImageAsBroken(failedUrl)
  else posterLoads.delete(failedUrl)
  restoreLastGoodPoster()
}

const loadPoster = (url) => {
  if (!url || isImageBroken(url)) return Promise.resolve(false)
  if (posterLoads.has(url)) return posterLoads.get(url)

  const request = (async () => {
    const retryDelays = [300, 900]
    for (let attempt = 0; attempt <= retryDelays.length; attempt += 1) {
      if (attempt > 0) {
        await new Promise(resolve => setTimeout(resolve, retryDelays[attempt - 1]))
      }

      const result = await new Promise(resolve => {
        const img = new Image()
        img.onload = () => {
          if (img.naturalWidth === 208 && img.naturalHeight === 304) {
            resolve('missing')
            return
          }
          resolve('loaded')
        }
        img.onerror = () => resolve('network-error')
        img.src = url
      })

      if (result === 'loaded') return true
      if (result === 'missing') {
        markImageAsBroken(url)
        return false
      }
    }

    // Network failures are retryable if the user selects this option again.
    // Only the in-flight promise is cached; failures are not treated as a
    // permanently broken URL for the rest of the page session.
    posterLoads.delete(url)
    return false
  })()
  posterLoads.set(url, request)
  return request
}

const posterOptions = computed(() => {
  if (show.value?.poster_options?.length) return show.value.poster_options
  if (show.value?.poster_large) {
    return [{ url: show.value.poster_large, source: 'main', variant: 'main', is_primary: true }]
  }
  return []
})

const posterLabel = (poster) => {
  const sourceLabels = { kinopub: 'KinoPub', tmdb: 'TMDB', kinopoisk: 'Кинопоиск', main: 'Основной' }
  const source = sourceLabels[poster.source] || poster.source || 'Источник'
  return poster.variant === '3d' ? `${source} (3D)` : source
}

const selectPoster = (index) => {
  const poster = posterOptions.value[index]
  if (!poster?.url || (index === activePosterIndex.value && poster.url === activePoster.value) || isImageBroken(poster.url)) return

  const selectionRequest = ++posterSelectionRequest
  activePosterIndex.value = index
  activePoster.value = ''
  activeBg.value = ''
  isPosterLoading.value = true
  isPosterBroken.value = false
  loadPoster(poster.url).then(loaded => {
    if (selectionRequest !== posterSelectionRequest) return
    if (!loaded) {
      restoreLastGoodPoster()
      return
    }
    activePoster.value = poster.url
  })
}

const setInitialPoster = (data) => {
  const primaryIndex = Math.max(0, posterOptions.value.findIndex(poster => poster.is_primary))
  activePosterIndex.value = primaryIndex
  // Do not start a second medium-poster request from the detail payload.
  // The card preview was already fetched before the user opened this layer.
  activePoster.value = posterPreviewUrl.value
  isPosterLoading.value = false
  // Keep the blurred hero background empty until the full poster succeeds;
  // reusing the preview as CSS background would create another image load.
  activeBg.value = ''
  isPosterBroken.value = isImageBroken(activePoster.value)
  lastGoodPoster.value = {
    url: activePoster.value,
    background: '',
    index: primaryIndex
  }

  const fullPosterUrl = data.poster_large || posterOptions.value[primaryIndex]?.url || posterOptions.value[0]?.url || ''
  if (props.demoMode || !fullPosterUrl || fullPosterUrl === requestedFullPosterUrl) return
  requestedFullPosterUrl = fullPosterUrl
  const fullPosterIndex = Math.max(0, posterOptions.value.findIndex(poster => poster.url === fullPosterUrl))

  // Let Vue paint the show details first. The full image is then downloaded
  // independently and only replaces the already-rendered preview on success.
  nextTick().then(() => new Promise(resolve => {
    requestAnimationFrame(() => requestAnimationFrame(resolve))
  })).then(() => {
    loadPoster(fullPosterUrl).then(loaded => {
      if (!loaded || requestedFullPosterUrl !== fullPosterUrl) return
      if (activePosterIndex.value === primaryIndex) {
        activePosterIndex.value = fullPosterIndex
        activePoster.value = fullPosterUrl
        activeBg.value = ''
        isPosterLoading.value = true
        isPosterBroken.value = false
      }
    })
  })
}

const cacheKey = computed(() => {
  return statsStore.isShared ? `${props.showId}_shared_${statsStore.sharedId}` : `${props.showId}`
})

const seasonsData = computed(() => {
  if (!hasShowData.value) return []
  if (props.demoMode) return demoSeasons.value
  return uiStore.episodesCache[cacheKey.value] || []
})

watch(seasonsData, (newVal) => {
  if (newVal && newVal.length > 0 && !activeSeasonStr.value) {
    activeSeasonStr.value = newVal[0].season_number
  }
}, { immediate: true })

const activeSeasonEpisodes = computed(() => {
  if (!activeSeasonStr.value || !seasonsData.value) return []
  const s = seasonsData.value.find(x => x.season_number === activeSeasonStr.value)
  return s ? s.episodes : []
})

const activeSeasonTotalDuration = computed(() => {
  if (!activeSeasonEpisodes.value.length) return ''
  const totalSec = activeSeasonEpisodes.value.reduce((sum, ep) => sum + (ep.duration || 0), 0)
  return formatEpisodeDuration(totalSec)
})

const formatEpisodeDuration = (sec) => {
  if (!sec) return ''
  const totalM = Math.floor(sec / 60)
  const h = Math.floor(totalM / 60)
  const remM = totalM % 60
  if (h > 0) {
      if (remM > 0) return `${h}ч ${remM}м`
      return `${h}ч`
  }
  return `${totalM}м`
}

const showWishlistGuide = computed(() => !props.demoMode && statsStore.currentStats && statsStore.currentStats.summary?.wishlist_added === 0 && !uiStore.dismissedHints['wishlist_guide'])
const showViewGuide = computed(() => !props.demoMode && statsStore.currentStats && statsStore.currentStats.summary?.total_views === 0 && !uiStore.dismissedHints['view_guide'])
const showRateGuide = computed(() => !props.demoMode && statsStore.currentStats && statsStore.currentStats.ratings?.total === 0 && !uiStore.dismissedHints['rate_guide'])
const showMuteGuide = computed(() => !uiStore.dismissedHints['mute_guide'] && !hasAnyMuted.value)

const currentPersonalRating = computed(() => {
  if (props.demoMode) return null
  if (!hasShowData.value) return null
  if (statsStore.isShared) {
    return show.value.personal_rating
  }
  const local = statsStore.userShowRatings[show.value.id]
  return local !== undefined ? local : show.value.personal_rating
})

const viewerRating = computed(() => {
  return currentPersonalRating.value
})

const isSeries = computed(() => {
  return hasShowData.value && isSeriesType(show.value.type)
})

const isSeasonFullyWatched = (s) => {
  return s.episodes && s.episodes.length > 0 && s.episodes.every(e => e.watched)
}

const getSeasonButtonStyle = (s) => {
  const isActive = activeSeasonStr.value === s.season_number
  const isWatched = isSeasonFullyWatched(s)

  if (isActive) {
    return 'background: var(--accent); color: white; border-color: var(--accent);'
  }
  if (isWatched) {
    return 'background: var(--accent-dim); color: var(--accent); border-color: var(--accent);'
  }
  return 'background: var(--bg-input); color: var(--text-secondary); border-color: var(--border);'
}

const isAllEpisodesWatched = computed(() => {
  if (!hasShowData.value) return false
  if (!isSeries.value) return !!lastViewDisplay.value
  if (!seasonsData.value || seasonsData.value.length === 0) return false
  return seasonsData.value.every(s => s.episodes && s.episodes.length > 0 && s.episodes.every(e => e.watched))
})

const isActiveSeasonFullyWatched = computed(() => {
  if (!activeSeasonStr.value || !seasonsData.value) return false
  const activeS = seasonsData.value.find(x => x.season_number === activeSeasonStr.value)
  return activeS ? isSeasonFullyWatched(activeS) : false
})

const showTypeRu = computed(() => {
  if (!hasShowData.value) return ''
  return formatShowTypeRu(show.value.type)
})

const showStatusRu = computed(() => {
  if (!hasShowData.value) return ''
  const mapping = {
    'Finished': 'Завершен',
    'Ongoing': 'В эфире',
    'Filming': 'Съемки',
    'Post Production': 'Постпродакшен',
    'Pre Production': 'Препродакшен'
  }
  return mapping[show.value.status] || show.value.status || ''
})

const shouldShowStatus = computed(() => {
  if (!hasShowData.value || !show.value.status) return false
  if (!isSeries.value) return false
  return true
})

const lastViewDisplay = computed(() => {
  if (props.demoMode) return null
  if (!hasShowData.value) return null
  return show.value.last_view?.display || null
})

const loadShowData = async () => {
  if (!props.demoMode && uiStore.showsCache[cacheKey.value]) {
    const cachedData = uiStore.showsCache[cacheKey.value]
    show.value = cachedData
    hasShowData.value = true
    isMuted.value = cachedData.is_muted
    hasAnyMuted.value = cachedData.has_any_muted || false
    setInitialPoster(cachedData)
    if (cachedData.title) {
      const query = { ...router.currentRoute.value.query }
      if (!query.q) {
        query.q = cachedData.title
        uiStore.replaceQuery(query).catch(() => {})
      }
    }
  }

  try {
    const url = statsStore.isShared ? `show/${props.showId}/?shared_id=${statsStore.sharedId}` : `show/${props.showId}/`
    const data = await api.get(url)
    if (props.demoMode) {
      show.value = { ...data, personal_rating: null, internal_rating: null, last_view: null, is_muted: false, has_any_muted: false }
      hasShowData.value = true
      isMuted.value = false
      hasAnyMuted.value = false
    } else {
      show.value = data
      hasShowData.value = true
      isMuted.value = data.is_muted
      hasAnyMuted.value = data.has_any_muted || false
      uiStore.showsCache[cacheKey.value] = data
    }

    if (data.title) {
      const query = { ...router.currentRoute.value.query }
      if (!query.q) {
        query.q = data.title
        uiStore.replaceQuery(query).catch(() => {})
      }
    }

    if (isSeriesType(data.type)) {
      if (props.demoMode) {
        const payload = { show_id: props.showId }
        api.post('get_episodes/', payload).then(res => {
          demoSeasons.value = (res.seasons || []).map(season => ({
            ...season,
            episodes: (season.episodes || []).map(episode => ({ ...episode, watched: false, rating: null }))
          }))
        }).catch(() => {})
      } else if (!uiStore.episodesCache[cacheKey.value]) {
        const payload = { show_id: props.showId }
        if (statsStore.isShared) {
          payload.shared_id = statsStore.sharedId
        }
        api.post('get_episodes/', payload).then(res => {
          uiStore.episodesCache[cacheKey.value] = res.seasons || []
        }).catch(() => {})
      }
    }

    setInitialPoster(data)
  } catch (e) {
    if (!hasShowData.value) {
      console.error('[ShowDetailsLayer] Failed to load show:', e)
      uiStore.showToast('Ошибка загрузки')
      uiStore.popLayer()
    }
  }
}

const isTogglingMute = ref(false)
const toggleMute = async () => {
  if (isTogglingMute.value) return
  isTogglingMute.value = true
  
  if (window.navigator.vibrate) {
    window.navigator.vibrate(10)
  }

  const previousMuteValue = isMuted.value
  const nextMuteValue = !previousMuteValue

  isMuted.value = nextMuteValue
  const localMessage = nextMuteValue ? 'Уведомления отключены' : 'Уведомления включены'
  uiStore.showToast(localMessage)

  if (props.demoMode) {
    isTogglingMute.value = false
    return
  }

  if (uiStore.showsCache[cacheKey.value]) {
    uiStore.showsCache[cacheKey.value].is_muted = nextMuteValue
  }

  try {
    const data = await api.post('toggle_mute_notification/', {
      show_id: props.showId,
      mute: nextMuteValue
    })
    isMuted.value = data.is_muted
    hasAnyMuted.value = data.has_any_muted || false
    if (uiStore.showsCache[cacheKey.value]) {
      uiStore.showsCache[cacheKey.value].is_muted = data.is_muted
      uiStore.showsCache[cacheKey.value].has_any_muted = data.has_any_muted
    }
  } catch (e) {
    console.error('[ShowDetailsLayer] Toggle mute error:', e)
    isMuted.value = previousMuteValue
    if (uiStore.showsCache[cacheKey.value]) {
      uiStore.showsCache[cacheKey.value].is_muted = previousMuteValue
    }
    uiStore.showToast('Не удалось обновить статус подписки')
  } finally {
    isTogglingMute.value = false
  }
}

onMounted(loadShowData)

watch(() => uiStore.modals.rateShow.isOpen, async (newVal, oldVal) => {
  if (props.demoMode) return
  if (oldVal === true && newVal === false) {
    await loadShowData()
    if (isSeries.value) {
        const payload = { show_id: props.showId }
        if (statsStore.isShared) {
          payload.shared_id = statsStore.sharedId
        }
        const res = await api.post('get_episodes/', payload)
        uiStore.episodesCache[cacheKey.value] = res.seasons || []
    }
  }
})

watch(() => uiStore.modals.addView.isOpen, async (newVal, oldVal) => {
  if (props.demoMode) return
  if (oldVal === true && newVal === false) {
    await loadShowData()
    if (isSeries.value) {
        const payload = { show_id: props.showId }
        if (statsStore.isShared) {
          payload.shared_id = statsStore.sharedId
        }
        const res = await api.post('get_episodes/', payload)
        uiStore.episodesCache[cacheKey.value] = res.seasons || []
    }
    statsStore.fetchStats(statsStore.currentYear, true, true)
    statsStore.fetchStats('all', true, true)
  }
})

const openEpisodeModal = (ep) => {
  let initialVal = ep.rating || null
  if (statsStore.isShared) {
    const cacheSeasons = uiStore.episodesCache[cacheKey.value] || []
    const cacheSeason = cacheSeasons.find(s => s.season_number === activeSeasonStr.value)
    const cacheEp = cacheSeason?.episodes?.find(e => e.episode_number === ep.episode_number)
    initialVal = cacheEp?.rating || null
  }
  uiStore.openModal('rateShow', {
      showId: show.value.id,
      title: show.value.title,
      initialValue: initialVal,
      type: show.value.type,
      level: 'score',
      season: activeSeasonStr.value,
      episode: ep.episode_number
  })
}

const handleMovieBlockClick = () => {
  if (isAllEpisodesWatched.value) {
    openRating()
  } else {
    openAddView()
  }
}

const openWishlistModal = () => {
  if (props.demoMode) {
    uiStore.openModal('wlFolder', { showId: show.value.id, title: show.value.title, demoMode: true })
    return
  }
  uiStore.dismissHint('wishlist_guide')
  uiStore.openModal('wlFolder', { showId: show.value.id, title: show.value.title })
}

const openRating = () => {
  uiStore.dismissHint('rate_guide')
  uiStore.openModal('rateShow', {
    showId: show.value.id,
    title: show.value.title,
    initialValue: props.demoMode ? null : (statsStore.userShowRatings[show.value.id] !== undefined ? statsStore.userShowRatings[show.value.id] : show.value.personal_rating),
    type: show.value.type,
    demoMode: props.demoMode
  })
}

const openAddView = (seasonNum = null, episodeNum = null) => {
  const s = typeof seasonNum === 'number' || typeof seasonNum === 'string' ? seasonNum : null
  const e = typeof episodeNum === 'number' || typeof episodeNum === 'string' ? episodeNum : null
  uiStore.dismissHint('view_guide')
  uiStore.openModal('addView', { 
    showId: show.value.id, 
    title: show.value.title, 
    type: show.value.type,
    season: s,
    episode: e,
    demoMode: props.demoMode
  })
}

const openShowHistory = () => {
  uiStore.openLayer('history', 'show_history', { show_id: show.value.id, title: 'История просмотров' })
}

const openRatingsDetails = (ratingType) => {
  uiStore.openModal('details', { showId: props.showId, ratingType })
}
</script>

<style scoped>
.show-details-hero {
    /* The shared hero zoom animation makes the poster visibly shrink after mount. */
    animation: none;
    /* Keep the poster in the normal content flow instead of centering it in a
       viewport-sized hero while the show details are loading. */
    height: auto;
    min-height: 0;
    padding: clamp(64px, 8vh, 100px) 20px 32px;
    align-items: flex-start;
    /* Keep async detail content from shrinking the hero and moving its poster. */
    flex-shrink: 0;
    /* Do not apply the shared hero mask to the poster or its top edge. */
    mask-image: none;
    -webkit-mask-image: none;
}

.show-details-hero + .show-info {
    /* The global detail layout overlaps info with its tall hero; this hero now
       ends at the poster slot, so keep the title below the poster. */
    margin-top: 16px;
}

.show-hero-controls {
    position: relative;
    z-index: 3;
    /* Reserve the poster's full rectangle before any image has loaded. */
    width: min(70vw, 36vh, 300px);
    height: min(105vw, 54vh, 450px);
    box-sizing: border-box;
    flex: 0 0 auto;
    display: flex;
    align-items: flex-end;
}

.show-poster-frame-inner {
    position: relative;
    width: 100%;
    height: 100%;
    min-width: 0;
    flex: 0 0 auto;
}

.show-poster-frame-inner > .hero-poster {
    position: absolute;
    inset: 0;
    display: block;
    width: 100%;
    height: 100%;
    flex: none;
}

.detail-wishlist-btn:disabled,
.detail-add-view-btn:disabled,
.detail-rate-btn:disabled {
    opacity: 0.42 !important;
    filter: grayscale(0.65);
    cursor: not-allowed !important;
    box-shadow: none !important;
    transform: none !important;
    transition: none !important;
}

.layer-title-main.is-loading,
.show-title.is-loading {
    color: transparent;
    position: relative;
    overflow: hidden;
    border-radius: 6px;
}

.layer-title-main.is-loading::after,
.show-title.is-loading::after,
.show-meta-tags.is-loading::before,
.plot-skeleton-lines {
    content: "";
    display: block;
    border-radius: 8px;
    background: linear-gradient(100deg, var(--bg-input) 30%, var(--bg-card) 50%, var(--bg-input) 70%);
    background-size: 300% 100%;
    animation: show-detail-shimmer 1.2s ease-in-out infinite;
}

.layer-title-main.is-loading::after {
    position: absolute;
    inset: 2px 0;
    width: min(42vw, 170px);
}

.show-title.is-loading::after {
    position: absolute;
    inset: 2px 14%;
    height: 0.9em;
}

.show-meta-tags.is-loading {
    min-height: 28px;
    align-items: center;
}

.show-meta-tags.is-loading::before {
    width: 38%;
    height: 24px;
}

.show-meta-tags.loading-facts.is-loading::before {
    width: 52%;
}

.show-meta-tags.loading-ratings.is-loading::before {
    width: 44%;
}

.plot-box.is-loading {
    min-height: 92px;
    background: transparent;
    border: 0;
}

.plot-skeleton-lines {
    height: 72px;
    margin: 4px 0;
}

@keyframes show-detail-shimmer {
    0% { background-position: 100% 0; }
    100% { background-position: -100% 0; }
}

.poster-switcher {
    position: absolute;
    z-index: 20;
    top: calc(100% + 7px);
    bottom: auto;
    left: 0;
    right: 0;
    display: flex;
    justify-content: center;
    align-items: center;
    gap: 3px;
    width: max-content;
    margin: 0 auto;
    padding: 0;
    border: 0;
    background: transparent;
    box-shadow: none;
}

.poster-dot {
    width: 16px;
    height: 8px;
    padding: 0;
    border: 0;
    border-radius: 999px;
    background: var(--border);
    color: var(--text-muted);
    cursor: pointer;
    touch-action: manipulation;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    transition: color 0.2s ease, background 0.2s ease, border-color 0.2s ease, transform 0.2s ease;
}

.poster-dot::before {
    content: none;
}

.poster-dot.active {
    width: 22px;
    background: var(--accent);
    box-shadow: 0 0 0 1px var(--accent);
}

.poster-dot:active {
    transform: scale(0.94);
}

/* Keep the compact controls comfortable on narrow screens without making
   them compete with the poster and primary actions. */
@media (max-width: 420px) {
    .poster-switcher {
        top: calc(100% + 7px);
    }
}

.hero-poster.is-blank {
    background: var(--bg-input);
    border-radius: 12px;
    border: 1px solid var(--border);
    box-shadow: 0 10px 40px rgba(0, 0, 0, 0.5);
}

.hero-poster.is-loading {
    background: var(--bg-input);
}

.ep-badge {
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    gap: 4px;
    background: var(--bg-input);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 8px 4px;
    cursor: pointer;
    transition: all 0.2s ease;
    position: relative;
    overflow: hidden;
    box-shadow: var(--shadow-sm);
    min-height: 48px;
}
.ep-badge:active {
    transform: scale(0.92);
}
.ep-badge.watched {
    background: var(--accent-dim);
    border-color: var(--accent);
}
.ep-num {
    font-size: 14px;
    font-weight: 900;
    color: var(--text-primary);
    line-height: 1;
}
.ep-badge.watched .ep-num {
    color: var(--accent);
}
.ep-dur {
    font-size: 10px;
    color: var(--text-muted);
    font-weight: 700;
    line-height: 1;
}
.ep-badge.watched .ep-dur {
    color: var(--text-secondary);
}
.ep-rating {
    font-size: 10px;
    font-weight: 800;
    color: #f1c40f;
    display: flex;
    align-items: center;
    gap: 2px;
    background: rgba(0,0,0,0.3);
    padding: 2px 6px;
    border-radius: 6px;
}
.ep-rating svg {
    width: 10px; height: 10px;
}
.ep-grid-btn {
    min-height: 64px;
    height: auto;
    padding: 6px !important;
}
</style>
