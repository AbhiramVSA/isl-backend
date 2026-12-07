<script lang="ts">
  import { onMount } from 'svelte';
  import { api, errorMessage, loadProfile } from '$lib/api/client';
  import { auth } from '$lib/auth.svelte';
  import { signOut } from '$lib/session';
  import { sosAlerts } from '$lib/realtime.svelte';
  import { toast } from '$lib/toast.svelte';
  import type { NotificationStatus, PushResult } from '$lib/types';
  import { permissionGroups } from '$lib/permissions';
  import Icon from '$lib/components/Icon.svelte';

  onMount(() => { loadProfile().catch(() => {}); loadPush(); });

  let push = $state<NotificationStatus | null>(null);
  let pushError = $state('');
  let testing = $state(false);
  let testResult = $state<{ ok: boolean; text: string } | null>(null);
  async function loadPush() {
    try { push = await api<NotificationStatus>('/officer/notifications/status'); pushError = ''; }
    catch (e) { pushError = errorMessage(e, 'Push status is unavailable.'); }
  }
  const devices = (count: number) => `${count} ${count === 1 ? 'device' : 'devices'}`;
  function describePush(result: PushResult): { ok: boolean; text: string } {
    if (result.skipped_unconfigured) return { ok: false, text: 'Not sent. Push is not configured on the server.' };
    if (!result.sent && !result.failed) return { ok: false, text: 'Not sent. No device is registered to your account.' };
    const retired = result.deactivated ? ` ${devices(result.deactivated)} no longer accepted push and ${result.deactivated === 1 ? 'was' : 'were'} removed.` : '';
    if (!result.sent) return { ok: false, text: `Delivery failed on ${devices(result.failed)}.${retired}` };
    return { ok: !result.failed, text: `Sent to ${devices(result.sent)}${result.failed ? `, failed on ${result.failed}` : ''}.${retired}` };
  }
  async function testPush() {
    testing = true; testResult = null;
    try { testResult = describePush(await api<PushResult>('/officer/notifications/test', { method: 'POST' })); await loadPush(); }
    catch (e) { testResult = { ok: false, text: errorMessage(e, 'The test push could not be sent.') }; }
    finally { testing = false; }
  }

  let current = $state(''); let next = $state(''); let confirm = $state(''); let saving = $state(false); let formError = $state('');
  const mismatch = $derived(confirm.length > 0 && confirm !== next);
  async function changePassword(event: SubmitEvent) {
    event.preventDefault(); formError = '';
    if (next !== confirm) { formError = 'The new passwords do not match.'; return; }
    saving = true;
    try {
      await api('/auth/password', { method: 'POST', body: JSON.stringify({ current_password: current, new_password: next }) });
      current = next = confirm = '';
      toast.success('Password changed. Other devices have been signed out.');
    } catch (e) { formError = errorMessage(e, 'Your password could not be changed.'); }
    finally { saving = false; }
  }
  const allowed = $derived(permissionGroups.map((group) => ({ ...group, items: group.items.filter((item) => auth.can(item.key)) })).filter((group) => group.items.length));
</script>

<svelte:head><title>Profile · Equal</title></svelte:head>
<div class="page-head"><div><p class="eyebrow">Your account</p><h1>Profile</h1><p>Your role, offices and sign-in settings.</p></div></div>

<div class="layout">
  <div class="col">
    <section class="panel identity">
      <div class="avatar">{(auth.name ?? 'E').charAt(0)}</div>
      <div><h2>{auth.name ?? 'Signed in'}</h2><p>{auth.profile?.email ?? ''}</p><span class="pill role {auth.profile?.role ?? 'OFFICER'}">{auth.roleLabel}</span></div>
    </section>
    <section class="panel">
      <h2>Offices</h2>
      {#if auth.profile?.global_scope}<p class="muted">Your role covers every office.</p>{/if}
      {#if auth.profile?.offices.length}<ul class="offices">{#each auth.profile.offices as office (office)}<li><Icon name="office" size={16} />{office}</li>{/each}</ul>
      {:else if !auth.profile?.global_scope}<p class="muted">You are not assigned to an office yet. Ask your office admin to add you.</p>{/if}
    </section>
    <section class="panel">
      <h2>What you can do</h2>
      {#each allowed as group (group.label)}<h3>{group.label}</h3><ul class="perms">{#each group.items as item (item.key)}<li><Icon name="check" size={15} />{item.label}</li>{/each}</ul>{/each}
    </section>
  </div>
  <div class="col">
    <section class="panel" aria-labelledby="alerts-title">
      <h2 id="alerts-title">Alerts &amp; push notifications</h2>
      <div class="alert-row">
        <div><strong>Phone push</strong>
          {#if pushError}<p class="bad" role="alert">{pushError}</p>
          {:else if !push}<p>Checking…</p>
          {:else if push.fcm_configured}<p>{push.active_tokens ? `${devices(push.active_tokens)} registered to your account.` : 'No device is registered to your account.'}</p>
          {:else}<p>{push.project_id_set ? 'The server has a Firebase project but no usable service account.' : 'The server has no Firebase service account.'} {devices(push.active_tokens)} registered.</p>{/if}
          {#if testResult}<p class={testResult.ok ? 'good' : 'bad'} role="status">{testResult.text}</p>{/if}
        </div>
        <div class="alert-side">
          {#if push}<span class="pill {push.fcm_configured ? 'ok' : 'off'}">{push.fcm_configured ? 'Configured' : 'Not configured'}</span>{/if}
          {#if pushError}<button type="button" class="button secondary small" onclick={loadPush}>Try again</button>{/if}
          {#if push?.fcm_configured}<button type="button" class="button secondary small" disabled={testing} onclick={testPush}><Icon name="send" size={14} />{testing ? 'Sending…' : 'Send test push'}</button>{/if}
        </div>
      </div>
      <div class="alert-row">
        <div><strong>Browser alerts</strong><p>{sosAlerts.permission === 'granted' ? 'Shown when a report or distress alert arrives while this tab is in the background.' : sosAlerts.permission === 'denied' ? 'Blocked for this site. Allow notifications in your browser’s site settings, then reload.' : sosAlerts.permission === 'unsupported' ? 'This browser cannot show desktop notifications.' : 'Get a desktop notification while this tab is in the background.'}</p></div>
        <div class="alert-side">
          {#if sosAlerts.permission === 'default'}<button type="button" class="button small" onclick={() => sosAlerts.askPermission()}><Icon name="bell" size={14} />Enable browser alerts</button>
          {:else}<span class="pill {sosAlerts.permission === 'granted' ? 'ok' : sosAlerts.permission === 'denied' ? 'warn' : 'off'}">{sosAlerts.permission === 'granted' ? 'On' : sosAlerts.permission === 'denied' ? 'Blocked' : 'Not supported'}</span>{/if}
        </div>
      </div>
      <div class="alert-row">
        <div><strong>SOS chime</strong><p>Plays for new reports, assignments and distress alerts on this browser.</p></div>
        <div class="alert-side">
          <button type="button" class="button secondary small" aria-pressed={!sosAlerts.muted} aria-label="SOS chime" onclick={() => sosAlerts.toggleMute()}><Icon name={sosAlerts.muted ? 'bell-off' : 'bell'} size={14} />{sosAlerts.muted ? 'Off' : 'On'}</button>
          <button type="button" class="button secondary small" onclick={() => sosAlerts.chime()}><Icon name="play" size={14} />Test alert chime</button>
        </div>
      </div>
    </section>
    <section class="panel">
      <h2>Change password</h2>
      <form class="stack" onsubmit={changePassword}>
        {#if formError}<div class="error" role="alert">{formError}</div>{/if}
        <label class="field">Current password<input type="password" bind:value={current} autocomplete="current-password" required /></label>
        <label class="field">New password <small>at least 10 characters</small><input type="password" bind:value={next} autocomplete="new-password" minlength="10" required /></label>
        <label class="field">Confirm new password<input type="password" bind:value={confirm} autocomplete="new-password" required aria-invalid={mismatch} />{#if mismatch}<small class="bad">Doesn’t match yet.</small>{/if}</label>
        <button class="button" disabled={saving || mismatch || next.length < 10}>{saving ? 'Saving…' : 'Change password'}</button>
      </form>
    </section>
    <button class="button secondary signout" onclick={signOut}><Icon name="logout" size={16} />Sign out of this device</button>
  </div>
</div>

<style>
  .layout{display:grid;grid-template-columns:1fr 1fr;gap:1rem;align-items:start}.col{display:grid;gap:1rem}
  .panel h2{font-size:1.05rem;margin:0 0 .8rem}
  .identity{display:flex;align-items:center;gap:1rem}.identity h2{margin:0}.identity p{margin:.15rem 0 .45rem;color:var(--muted)}
  .avatar{display:grid;place-items:center;width:60px;height:60px;border-radius:50%;background:var(--navy);color:#fff;font-size:1.5rem;font-weight:800;flex:0 0 auto}
  ul{list-style:none;padding:0;margin:0;display:grid;gap:.4rem}
  li{display:flex;align-items:center;gap:.5rem}.perms li :global(svg){color:var(--green)}
  h3{font-size:.72rem;letter-spacing:.07em;text-transform:uppercase;color:var(--muted);margin:1rem 0 .4rem}h3:first-of-type{margin-top:0}
  .stack{display:grid;gap:.9rem}.bad{color:var(--red)}
  .alert-row{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:.6rem 1rem;padding:.85rem 0;border-top:1px solid var(--line)}.alert-row:last-child{padding-bottom:0}
  .alert-row>div:first-child{flex:1 1 220px;min-width:0}
  .alert-row p{margin:.2rem 0 0;color:var(--muted);font-size:.88rem;line-height:1.45;overflow-wrap:anywhere}.alert-row p.bad{color:var(--red)}.alert-row p.good{color:var(--green)}
  .alert-side{display:flex;flex-wrap:wrap;align-items:center;gap:.5rem}
  .signout{display:none}
  @media(max-width:900px){.layout{grid-template-columns:1fr}.signout{display:inline-flex}}
</style>
