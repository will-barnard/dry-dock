<script setup>
import { onMounted, ref } from 'vue';
import { api } from '../api.js';

// Example feature: a list of notes stored in Postgres. Replace it.
const notes = ref([]);
const text = ref('');
const error = ref('');

async function load() {
  try { notes.value = await api('/notes'); error.value = ''; } catch (err) { error.value = err.message; }
}
async function add() {
  if (!text.value.trim()) return;
  try { await api('/notes', { method: 'POST', body: { text: text.value } }); text.value = ''; await load(); } catch (err) { error.value = err.message; }
}
onMounted(load);
</script>

<template>
  <h1>Notes</h1>
  <form class="row" @submit.prevent="add">
    <input v-model="text" placeholder="Write something" />
    <button>Add</button>
  </form>
  <p v-if="error" class="error">{{ error }}</p>
  <ul>
    <li v-for="n in notes" :key="n.id">{{ n.text }} <span class="muted">· {{ new Date(n.created_at).toLocaleString() }}</span></li>
  </ul>
  <p v-if="!notes.length && !error" class="muted">No notes yet.</p>
</template>

<style scoped>
.row { display: flex; gap: 0.5rem; }
.row input { flex: 1; }
</style>
