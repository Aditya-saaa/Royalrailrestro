document.addEventListener('DOMContentLoaded', function () {

  // ---------------------------------------------------------- quantity steppers
  function initQtySteppers() {
    document.querySelectorAll('.qty-stepper').forEach(function (stepper) {
      var minus = stepper.querySelector('.qty-minus');
      var plus = stepper.querySelector('.qty-plus');
      var input = stepper.querySelector('.qty-input');
      if (!minus || !plus || !input) return;
      var isAuto = stepper.classList.contains('auto-submit');

      function clamp(v) {
        var min = parseInt(input.min || '1', 10);
        var max = parseInt(input.max || '99', 10);
        if (isNaN(v)) v = min;
        return Math.max(min, Math.min(max, v));
      }
      function submitIfAuto() {
        if (!isAuto) return;
        var form = stepper.tagName === 'FORM' ? stepper : stepper.closest('form');
        if (form) form.submit();
      }
      minus.addEventListener('click', function () {
        input.value = clamp(parseInt(input.value, 10) - 1);
        submitIfAuto();
      });
      plus.addEventListener('click', function () {
        input.value = clamp(parseInt(input.value, 10) + 1);
        submitIfAuto();
      });
      input.addEventListener('change', function () {
        input.value = clamp(parseInt(input.value, 10));
        submitIfAuto();
      });
    });
  }

  // ---------------------------------------------------------- mobile nav toggle
  function initNavToggle() {
    var toggle = document.querySelector('.nav-toggle');
    var nav = document.getElementById('main-nav');
    if (!toggle || !nav) return;
    toggle.addEventListener('click', function () {
      var isOpen = nav.classList.toggle('is-open');
      toggle.setAttribute('aria-expanded', isOpen ? 'true' : 'false');
    });
    nav.querySelectorAll('a').forEach(function (link) {
      link.addEventListener('click', function () {
        nav.classList.remove('is-open');
        toggle.setAttribute('aria-expanded', 'false');
      });
    });
  }

  // ---------------------------------------------------------- flash auto-dismiss
  function initFlashDismiss() {
    document.querySelectorAll('.flash').forEach(function (el) {
      setTimeout(function () {
        el.style.transition = 'opacity 0.4s ease';
        el.style.opacity = '0';
      }, 5000);
    });
  }

  initQtySteppers();
  initNavToggle();
  initFlashDismiss();
});
