<script lang="ts">
  import { page } from '$app/state';
  let { children } = $props();
</script>

<!-- The page loads its data on mount; remount it when a link opens another report. -->
{#key page.params.id}{@render children()}{/key}
