// Progressive enhancement only: every form works without JavaScript.
(() => {
  const dialog = document.getElementById('delete-dialog');

  const openDialog = (trigger) => {
    if (!dialog || typeof dialog.showModal !== 'function') {
      const label = trigger.getAttribute('data-delete-action');
      if (label && window.confirm('Delete this memory? You can restore it later from Clean up.')) {
        submitDelete(trigger.dataset.deleteAction);
      }
      return;
    }
    dialog.dataset.returnFocus = trigger.id || '';
    dialog.showModal();
    const focusTarget = dialog.querySelector('button[type="submit"]');
    if (focusTarget) focusTarget.focus();
  };

  const submitDelete = (action) => {
    if (!action) return;
    const form = document.createElement('form');
    form.method = 'post';
    form.action = action;
    const token = document.querySelector('input[name="csrf_token"]');
    if (token) {
      const hidden = document.createElement('input');
      hidden.type = 'hidden';
      hidden.name = 'csrf_token';
      hidden.value = token.value;
      form.append(hidden);
    }
    document.body.append(form);
    form.submit();
  };

  document.querySelectorAll('[data-confirm-delete]').forEach((button) => {
    button.addEventListener('click', () => {
      button.id = button.id || 'delete-trigger';
      openDialog(button);
    });
  });

  if (dialog) {
    dialog.addEventListener('click', (event) => {
      if (event.target === dialog) dialog.close('cancel');
    });
    dialog.addEventListener('close', () => {
      const trigger = document.getElementById(dialog.dataset.returnFocus || '');
      if (trigger) trigger.focus();
      else document.getElementById('main')?.focus();
    });
  }

  document.querySelectorAll('[data-close-dialog]').forEach((button) => {
    button.addEventListener('click', () => dialog?.close('cancel'));
  });

  // Prevent double submits and show in-flight progress. Disabling is deferred so the
  // clicked button's name/value is still part of the submitted form data.
  document.querySelectorAll('form').forEach((form) => {
    form.addEventListener('submit', (event) => {
      form.setAttribute('aria-busy', 'true');
      const pending = event.submitter?.getAttribute('data-pending-label');
      if (pending) event.submitter.textContent = pending;
      window.setTimeout(() => {
        form.querySelectorAll('button[type="submit"]').forEach((button) => {
          button.disabled = true;
        });
      }, 0);
    });
  });

  // Restore history-restored pages with enabled controls.
  window.addEventListener('pageshow', () => {
    document.querySelectorAll('form[aria-busy="true"]').forEach((form) => {
      form.removeAttribute('aria-busy');
      form.querySelectorAll('button[type="submit"]').forEach((button) => {
        button.disabled = false;
      });
    });
  });

  // Confirm destructive submit buttons before they post.
  const confirmDialog = document.getElementById('confirm-dialog');
  let pendingButton = null;

  const proceed = (button) => {
    button.dataset.confirmed = '1';
    button.click();
  };

  document.querySelectorAll('button[data-confirm]').forEach((button) => {
    button.addEventListener('click', (event) => {
      if (button.dataset.confirmed === '1') {
        delete button.dataset.confirmed;
        return;
      }
      event.preventDefault();
      const message = button.dataset.confirm || 'Continue?';
      if (!confirmDialog || typeof confirmDialog.showModal !== 'function') {
        if (window.confirm(message)) proceed(button);
        return;
      }
      pendingButton = button;
      confirmDialog.querySelector('[data-confirm-message]').textContent = message;
      confirmDialog.showModal();
      confirmDialog.querySelector('[data-confirm-cancel]')?.focus();
    });
  });

  if (confirmDialog) {
    confirmDialog.querySelector('[data-confirm-accept]')?.addEventListener('click', () => {
      const button = pendingButton;
      pendingButton = null;
      confirmDialog.close('ok');
      if (button) proceed(button);
    });
    confirmDialog.querySelector('[data-confirm-cancel]')?.addEventListener('click', () => {
      confirmDialog.close('cancel');
    });
    confirmDialog.addEventListener('click', (event) => {
      if (event.target === confirmDialog) confirmDialog.close('cancel');
    });
    confirmDialog.addEventListener('close', () => {
      if (pendingButton) pendingButton.focus();
      pendingButton = null;
    });
  }

  // "Select all" for bulk cleanup actions.
  document.querySelectorAll('[data-select-all]').forEach((toggle) => {
    const form = document.getElementById(toggle.dataset.selectAll);
    if (!form) return;
    const boxes = () => form.querySelectorAll('input[type="checkbox"][name="ids"]');
    toggle.closest('[hidden]')?.removeAttribute('hidden');
    toggle.addEventListener('change', () => {
      boxes().forEach((box) => {
        box.checked = toggle.checked;
      });
    });
    form.addEventListener('change', (event) => {
      if (event.target === toggle) return;
      const all = Array.from(boxes());
      const checked = all.filter((box) => box.checked).length;
      toggle.checked = checked === all.length;
      toggle.indeterminate = checked > 0 && checked < all.length;
    });
  });

  // Copy a textarea's content to the clipboard.
  document.querySelectorAll('[data-copy-target]').forEach((button) => {
    const source = document.getElementById(button.dataset.copyTarget);
    const status = button.parentElement?.querySelector('[data-copy-status]');
    if (!source) return;
    button.hidden = false;
    button.addEventListener('click', async () => {
      try {
        await navigator.clipboard.writeText(source.value);
        if (status) status.textContent = 'Copied. Paste it into your agent chat.';
      } catch {
        source.focus();
        source.select();
        if (status) status.textContent = 'Selected. Press Ctrl+C or ⌘C to copy.';
      }
    });
  });

  // While an AI review or contradiction check runs, poll its status and reload once it is done.
  const aiRunning = document.querySelector('[data-ai-running]');
  if (aiRunning) {
    const scope = aiRunning.dataset.aiScope || '';
    const poll = async () => {
      try {
        const response = await fetch('/api/cleanup/ai', { headers: { Accept: 'application/json' } });
        const job = response.ok ? await response.json() : null;
        if (job && !job.running) {
          window.location.replace(`/cleanup?scope=${encodeURIComponent(scope)}`);
          return;
        }
        const progress = aiRunning.querySelector('[data-ai-progress]');
        if (job && progress && job.count) {
          progress.textContent = `${job.done || 0} of ${job.count} memories done`;
        }
      } catch {
        // Network hiccup: keep polling.
      }
      window.setTimeout(poll, 4000);
    };
    window.setTimeout(poll, 3000);
  }
})();
