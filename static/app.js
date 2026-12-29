/* OpenIncogni — progressive enhancement only. Everything works without this file. */
(function () {
  'use strict';

  function onReady(fn) {
    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', fn);
    } else {
      fn();
    }
  }

  /* ------------------------------------------------------------ Mobile sidebar */
  function initSidebar() {
    var toggle = document.getElementById('menu-toggle');
    var sidebar = document.getElementById('sidebar');
    var backdrop = document.getElementById('nav-backdrop');
    if (!toggle || !sidebar) return;

    function setOpen(open) {
      sidebar.classList.toggle('open', open);
      if (backdrop) backdrop.classList.toggle('show', open);
      toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
    }

    toggle.addEventListener('click', function () {
      setOpen(!sidebar.classList.contains('open'));
    });
    if (backdrop) {
      backdrop.addEventListener('click', function () { setOpen(false); });
    }
    document.addEventListener('keydown', function (event) {
      if (event.key === 'Escape' && sidebar.classList.contains('open')) setOpen(false);
    });
    sidebar.addEventListener('click', function (event) {
      var link = event.target.closest ? event.target.closest('a') : null;
      if (link && window.matchMedia('(max-width: 1000px)').matches) setOpen(false);
    });
    window.addEventListener('resize', function () {
      if (!window.matchMedia('(max-width: 1000px)').matches) setOpen(false);
    });
  }

  /* ------------------------------------------------------------ Flash messages */
  function initFlashes() {
    document.addEventListener('click', function (event) {
      var closer = event.target.closest ? event.target.closest('.flash-close') : null;
      if (!closer) return;
      var flash = closer.closest('.flash');
      if (flash) flash.remove();
    });
  }

  /* ------------------------------------------------------------ Confirm before submitting */
  function initConfirm() {
    document.addEventListener('submit', function (event) {
      var form = event.target;
      if (!form || !form.matches || !form.matches('form[data-confirm]')) return;
      var message = form.getAttribute('data-confirm');
      if (!message) return;
      if (form.dataset.confirmed === '1') {
        delete form.dataset.confirmed;
        return;
      }
      if (!window.confirm(message)) {
        event.preventDefault();
        event.stopImmediatePropagation();
      }
    }, true);
  }

  /* ------------------------------------------------------------ Copy to clipboard */
  function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) {
      return navigator.clipboard.writeText(text);
    }
    return new Promise(function (resolve, reject) {
      var area = document.createElement('textarea');
      area.value = text;
      area.setAttribute('readonly', '');
      area.className = 'clipboard-helper';
      document.body.appendChild(area);
      area.select();
      try {
        if (document.execCommand('copy')) resolve(); else reject(new Error('copy failed'));
      } catch (err) {
        reject(err);
      } finally {
        document.body.removeChild(area);
      }
    });
  }

  function initCopy() {
    document.addEventListener('click', function (event) {
      var button = event.target.closest ? event.target.closest('[data-copy-target]') : null;
      if (!button) return;
      var selector = button.getAttribute('data-copy-target');
      var target = null;
      try { target = document.querySelector(selector); } catch (err) { target = null; }
      if (!target) return;
      var text = 'value' in target && target.tagName !== 'PRE' && target.tagName !== 'DIV'
        ? target.value
        : target.innerText;
      copyText(text || '').then(function () {
        button.classList.add('copied');
        var previous = button.getAttribute('aria-label');
        if (previous) button.setAttribute('aria-label', 'Copied');
        var timer = button.querySelector('.copy-flash');
        if (!timer) {
          timer = document.createElement('span');
          timer.className = 'copy-flash';
          timer.setAttribute('role', 'status');
          button.appendChild(timer);
        }
        timer.textContent = ' Copied';
        window.setTimeout(function () {
          button.classList.remove('copied');
          if (previous) button.setAttribute('aria-label', previous);
          if (timer && timer.parentNode) timer.parentNode.removeChild(timer);
        }, 1600);
      }).catch(function () {
        button.classList.add('copy-failed');
        window.setTimeout(function () { button.classList.remove('copy-failed'); }, 1600);
      });
    });
  }

  /* ------------------------------------------------------------ Password strength meter */
  function scorePassword(value) {
    if (!value) return 0;
    var score = 0;
    if (value.length >= 10) score += 1;
    if (value.length >= 14) score += 1;
    if (/[a-z]/.test(value) && /[A-Z]/.test(value)) score += 1;
    if (/\d/.test(value)) score += 1;
    if (/[^A-Za-z0-9]/.test(value)) score += 1;
    if (/^(.)\1+$/.test(value)) return 1;
    if (value.length < 8) return 1;
    return Math.max(1, Math.min(4, score));
  }

  function initStrength() {
    var inputs = document.querySelectorAll('input[data-strength]');
    Array.prototype.forEach.call(inputs, function (input) {
      var meter = document.getElementById(input.getAttribute('data-strength'));
      if (!meter) return;
      var caption = meter.querySelector('small');
      var original = caption ? caption.textContent : '';
      var labels = ['', 'Weak', 'Fair', 'Good', 'Strong'];
      function update() {
        var value = input.value || '';
        var level = scorePassword(value);
        if (level) meter.setAttribute('data-level', String(level));
        else meter.removeAttribute('data-level');
        if (caption) caption.textContent = value ? labels[level] + ' — ' + original : original;
      }
      input.addEventListener('input', update);
      update();
    });
  }

  /* ------------------------------------------------------------ Auto-send confirmation */
  function initAutoSend() {
    var box = document.getElementById('auto-send-confirm');
    if (!box) return;
    var form = box.closest('form');
    if (!form) return;
    var checkbox = form.querySelector('input[name="auto_send"]');
    var password = box.querySelector('input[name="confirm_password"]');
    if (!checkbox) return;
    function sync() {
      var on = checkbox.checked;
      if (on) {
        box.removeAttribute('hidden');
        if (password) password.disabled = false;
      } else {
        box.setAttribute('hidden', '');
        if (password) {
          password.disabled = true;
          password.value = '';
        }
      }
    }
    checkbox.addEventListener('change', sync);
    sync();
  }

  /* ------------------------------------------------------------ Schedule task options */
  function initScheduleOptions() {
    var selects = document.querySelectorAll('select[data-schedule-kind]');
    Array.prototype.forEach.call(selects, function (select) {
      var form = select.closest('form');
      if (!form) return;
      var blocks = form.querySelectorAll('[data-option-for]');
      function sync() {
        var kind = select.value;
        Array.prototype.forEach.call(blocks, function (block) {
          var kinds = (block.getAttribute('data-option-for') || '').split(/\s+/);
          if (kinds.indexOf(kind) === -1) block.setAttribute('hidden', '');
          else block.removeAttribute('hidden');
        });
      }
      select.addEventListener('change', sync);
      sync();
    });
  }

  /* ------------------------------------------------------------ Close inline popovers */
  function initPopovers() {
    document.addEventListener('click', function (event) {
      var open = document.querySelectorAll('details.inline-details[open]');
      Array.prototype.forEach.call(open, function (details) {
        if (!details.contains(event.target)) details.removeAttribute('open');
      });
    });
    document.addEventListener('keydown', function (event) {
      if (event.key !== 'Escape') return;
      var open = document.querySelectorAll('details.inline-details[open]');
      Array.prototype.forEach.call(open, function (details) { details.removeAttribute('open'); });
    });
  }

  onReady(function () {
    initSidebar();
    initFlashes();
    initConfirm();
    initCopy();
    initStrength();
    initAutoSend();
    initScheduleOptions();
    initPopovers();
  });
})();
