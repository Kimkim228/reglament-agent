/* Помощник по регламентам — интерфейс (чат, аналитика, демо-почта).
   Один файл без сборки и внешних зависимостей. Страница выбирается по <body data-page="…">.
   Строки с сервера (тексты регламентов, письма) попадают в DOM только через textContent. */
(function () {
  'use strict';

  var API = 'api/';
  var POLL_MS = 5000;

  // ------------------------------------------------------------------ общие помощники

  function $(selector, root) { return (root || document).querySelector(selector); }

  /** Создать элемент. props: class, text, dataset, on<event>, остальные — атрибуты. */
  function el(tag, props, children) {
    var node = document.createElement(tag);
    if (props) {
      Object.keys(props).forEach(function (key) {
        var value = props[key];
        if (value == null || value === false) return;
        if (key === 'class') node.className = value;
        else if (key === 'text') node.textContent = str(value);
        else if (key === 'dataset') Object.keys(value).forEach(function (k) { node.dataset[k] = value[k]; });
        else if (key.slice(0, 2) === 'on' && typeof value === 'function') node.addEventListener(key.slice(2), value);
        else if (value === true) node.setAttribute(key, '');
        else node.setAttribute(key, String(value));
      });
    }
    append(node, children);
    return node;
  }

  function append(node, children) {
    if (children == null || children === false) return node;
    if (!Array.isArray(children)) children = [children];
    children.forEach(function (child) {
      if (child == null || child === false) return;
      node.appendChild(child instanceof Node ? child : document.createTextNode(str(child)));
    });
    return node;
  }

  function clear(node) { while (node.firstChild) node.removeChild(node.firstChild); }

  function str(value) {
    if (value == null) return '';
    if (typeof value === 'string') return value;
    if (typeof value === 'object') { try { return JSON.stringify(value); } catch (e) { return String(value); } }
    return String(value);
  }

  function arr(value) { return Array.isArray(value) ? value : []; }

  function num(value) {
    var n = Number(value);
    return isFinite(n) ? n.toLocaleString('ru-RU', { maximumFractionDigits: 1 }) : '0';
  }

  function seconds(ms) {
    var n = Number(ms);
    if (!isFinite(n)) return '';
    return (n / 1000).toLocaleString('ru-RU', { minimumFractionDigits: 1, maximumFractionDigits: 1 }) + ' с';
  }

  function rub(value) {
    var n = Number(value);
    if (!isFinite(n) || n <= 0) return '';
    if (n < 0.01) return '< 0,01 ₽';
    return n.toLocaleString('ru-RU', { minimumFractionDigits: 2, maximumFractionDigits: 2 }) + ' ₽';
  }

  function plural(n, forms) {
    var a = Math.abs(Number(n) || 0) % 100, b = a % 10;
    if (a > 10 && a < 20) return forms[2];
    if (b === 1) return forms[0];
    if (b >= 2 && b <= 4) return forms[1];
    return forms[2];
  }

  function fmtDate(value) {
    if (!value) return '—';
    var d = new Date(value);
    if (isNaN(d.getTime())) return str(value);
    return d.toLocaleString('ru-RU', { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' });
  }

  function parsePayload(value) {
    if (value && typeof value === 'object') return value;
    if (typeof value === 'string' && value) {
      try { var parsed = JSON.parse(value); return parsed && typeof parsed === 'object' ? parsed : {}; }
      catch (e) { return {}; }
    }
    return {};
  }

  function storage(kind) {
    return {
      get: function (key) { try { return window[kind].getItem(key) || ''; } catch (e) { return ''; } },
      set: function (key, value) { try { window[kind].setItem(key, value); } catch (e) { /* хранилище недоступно */ } },
      remove: function (key) { try { window[kind].removeItem(key); } catch (e) { /* хранилище недоступно */ } }
    };
  }
  var local = storage('localStorage');
  var session = storage('sessionStorage');

  // Случайный идентификатор браузера. По нему «Демо-почта» даёт ответить только на свои обращения,
  // а разъяснение, данное с неё, видно только в этом браузере.
  var KEY_VISITOR = 'ra_visitor_id';
  var VISITOR_RE = /^v_[0-9a-f]{16,40}$/;
  var memoryVisitor = '';
  function visitorId() {
    var value = local.get(KEY_VISITOR) || session.get(KEY_VISITOR) || memoryVisitor;
    if (VISITOR_RE.test(value)) return value;
    var bytes = new Uint8Array(12);
    if (window.crypto && window.crypto.getRandomValues) window.crypto.getRandomValues(bytes);
    else for (var i = 0; i < bytes.length; i++) bytes[i] = Math.floor(Math.random() * 256);
    value = 'v_' + Array.prototype.map.call(bytes, function (b) { return ('0' + b.toString(16)).slice(-2); }).join('');
    memoryVisitor = value;
    local.set(KEY_VISITOR, value);
    session.set(KEY_VISITOR, value);
    return value;
  }

  function HttpError(status, message) { this.name = 'HttpError'; this.status = status; this.message = message; }
  HttpError.prototype = Object.create(Error.prototype);

  /** Текст ошибки из ответа сервера: FastAPI кладёт его в поле detail. */
  function errorFromResponse(response) {
    return response.text().then(function (body) {
      var detail = '';
      try {
        var data = JSON.parse(body);
        var d = data && (data.detail || data.error || data.message);
        if (Array.isArray(d)) detail = d.map(function (item) { return item && item.msg ? item.msg : str(item); }).join('; ');
        else detail = str(d);
      } catch (e) { /* не JSON */ }
      return new HttpError(response.status, 'Сервер ответил ошибкой ' + response.status + (detail ? ': ' + detail : ''));
    }, function () {
      return new HttpError(response.status, 'Сервер ответил ошибкой ' + response.status);
    });
  }

  function apiJson(path, options) {
    options = options || {};
    var init = { method: options.method || 'GET', headers: { 'Accept': 'application/json', 'X-Visitor-Id': visitorId() },
                 signal: options.signal };
    if (options.json !== undefined) {
      init.headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(options.json);
    }
    return fetch(path, init).then(function (response) {
      if (!response.ok) return errorFromResponse(response).then(function (err) { throw err; });
      return response.json();
    });
  }

  function humanError(err) {
    if (err instanceof HttpError) return err.message;
    if (err && err.name === 'TypeError') return 'Не удалось связаться с сервером. Проверьте соединение и повторите.';
    if (err && err.name === 'SyntaxError') return 'Сервер вернул ответ в непонятном формате.';
    return (err && err.message) || 'Неизвестная ошибка.';
  }

  /** Читать поток NDJSON: по одной JSON-строке на событие. */
  function readNdjson(response, onEvent, onBadLine) {
    function handleLine(line) {
      line = line.trim();
      if (!line) return;
      var event;
      try { event = JSON.parse(line); } catch (e) { onBadLine(line); return; }
      if (event && typeof event === 'object') onEvent(event);
    }
    if (!response.body || !response.body.getReader || typeof TextDecoder === 'undefined') {
      return response.text().then(function (text) { text.split('\n').forEach(handleLine); });
    }
    var reader = response.body.getReader();
    var decoder = new TextDecoder('utf-8');
    var buffer = '';
    function pump() {
      return reader.read().then(function (chunk) {
        if (chunk.done) {
          buffer += decoder.decode();
          handleLine(buffer);
          return undefined;
        }
        buffer += decoder.decode(chunk.value, { stream: true });
        var index;
        while ((index = buffer.indexOf('\n')) >= 0) {
          handleLine(buffer.slice(0, index));
          buffer = buffer.slice(index + 1);
        }
        return pump();
      });
    }
    return pump();
  }

  // ------------------------------------------------------------------ чат

  var KEY_EMAIL = 'ra_user_email';
  var KEY_CONVERSATION = 'ra_conversation_id';
  var EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;
  var panelSeq = 0;

  function initChat() {
    var messagesEl = $('#messages');
    var welcomeEl = $('#welcome');
    var form = $('#composer-form');
    var input = $('#message-input');
    var sendBtn = $('#send-btn');
    var newBtn = $('#new-chat-btn');
    var emailInput = $('#user-email');
    var emailHint = $('#user-email-hint');
    var baseTitle = document.title;

    var state = {
      // Диалог переживает закрытие вкладки: вернувшись, сотрудник увидит пришедший ответ службы качества
      conversationId: local.get(KEY_CONVERSATION) || session.get(KEY_CONVERSATION),
      cursor: 0,            // наибольший id сообщения, полученный опросом
      rendered: {},         // id сообщений, которые уже показаны
      busy: false,
      polling: false,
      controller: null
    };

    // --- почта пользователя
    emailInput.value = local.get(KEY_EMAIL);
    function userEmail() {
      var value = emailInput.value.trim();
      return EMAIL_RE.test(value) ? value : '';
    }
    function checkEmail() {
      var value = emailInput.value.trim();
      var bad = value !== '' && !EMAIL_RE.test(value);
      if (bad) emailInput.setAttribute('aria-invalid', 'true'); else emailInput.removeAttribute('aria-invalid');
      emailHint.hidden = !bad;
    }
    emailInput.addEventListener('input', function () {
      local.set(KEY_EMAIL, emailInput.value.trim());
      if (!emailHint.hidden) checkEmail();
    });
    emailInput.addEventListener('blur', checkEmail);
    checkEmail();

    // --- прокрутка
    function scrollToBottom() {
      window.scrollTo(0, document.documentElement.scrollHeight);
    }
    function reveal(row) {
      // Длинный ответ показываем с начала, короткий — просто прижимаем к низу.
      var room = window.innerHeight - 220;
      if (row.offsetHeight > room) row.scrollIntoView({ block: 'start' });
      else scrollToBottom();
    }

    function addRow(row) {
      welcomeEl.hidden = true;
      messagesEl.appendChild(row);
      return row;
    }

    function setBusy(busy) {
      state.busy = busy;
      input.disabled = busy;
      sendBtn.disabled = busy;
      Array.prototype.forEach.call(document.querySelectorAll('.example-chip'), function (b) { b.disabled = busy; });
    }

    /** Кнопки прошлых ответов (варианты уточнения, эскалация) относятся к прошлому вопросу — выключаем. */
    function retireActions() {
      Array.prototype.forEach.call(messagesEl.querySelectorAll('.btn--option'), function (b) { b.disabled = true; });
      Array.prototype.forEach.call(messagesEl.querySelectorAll('.bubble__actions--escalate'), function (n) { n.remove(); });
    }

    function setConversation(id) {
      state.conversationId = id;
      session.remove(KEY_CONVERSATION);
      if (id) local.set(KEY_CONVERSATION, id); else local.remove(KEY_CONVERSATION);
    }

    // --- пузыри

    function userRow(text) {
      return el('div', { class: 'row row--user' }, el('div', { class: 'bubble', text: text }));
    }

    function pendingRow() {
      var started = Date.now();
      var label = el('span', { class: 'status__text', text: 'Читаю вопрос…' });
      var time = el('span', { class: 'status__time', 'aria-hidden': 'true' });
      var row = el('div', { class: 'row row--bot' },
        el('div', { class: 'bubble bubble--pending' },
          el('div', { class: 'status' }, [el('span', { class: 'spinner', 'aria-hidden': 'true' }), label, time])));
      var timer = setInterval(function () {
        var s = Math.round((Date.now() - started) / 1000);
        if (s >= 3) time.textContent = s + ' с';
      }, 1000);
      return {
        node: row,
        setStatus: function (text) { if (text) label.textContent = text; },
        replace: function (newRow) {
          clearInterval(timer);
          if (row.parentNode) row.parentNode.replaceChild(newRow, row); else addRow(newRow);
        },
        remove: function () { clearInterval(timer); row.remove(); }
      };
    }

    function textBlocks(text) {
      return str(text).split(/\n{2,}/).filter(function (part) { return part.trim(); })
        .map(function (part) { return el('p', { class: 'bubble__text', text: part.trim() }); });
    }

    function findQuote(text, quote) {
      if (!quote || !text) return null;
      var at = text.indexOf(quote);
      if (at >= 0) return [at, at + quote.length];
      // Цитата могла отличаться пробелами и переносами строк — ищем терпимо.
      var words = quote.trim().split(/\s+/).map(function (w) { return w.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'); });
      if (!words.length || words.length > 400) return null;
      try {
        var match = new RegExp(words.join('\\s+'), 'i').exec(text);
        if (match) return [match.index, match.index + match[0].length];
      } catch (e) { /* слишком сложный шаблон — обойдёмся без подсветки */ }
      return null;
    }

    function sameText(a, b) {
      return a.replace(/\s+/g, ' ').trim() === b.replace(/\s+/g, ' ').trim();
    }

    function sourcePanel(source, isFaq, id) {
      var quote = str(source.quote).trim();
      var full = str(source.text).trim();
      var panel = el('div', { class: 'source-panel' + (isFaq ? ' source-panel--faq' : ''), id: id, hidden: true });

      var title = str(source.doc_title) || str(source.label);
      var meta = [];
      if (isFaq) meta.push('Разъяснение службы качества');
      if (source.clause_no) meta.push('п. ' + str(source.clause_no));
      if (source.division) meta.push(str(source.division));
      if (title) panel.appendChild(el('div', { class: 'source-panel__title', text: title }));
      if (meta.length) panel.appendChild(el('div', { class: 'source-panel__meta', text: meta.join(' · ') }));

      if (quote) {
        panel.appendChild(el('div', { class: 'source-panel__label', text: 'Цитата' }));
        panel.appendChild(el('blockquote', { class: 'source-panel__quote' }, el('mark', { text: quote })));
      }
      if (full && !(quote && sameText(quote, full))) {
        panel.appendChild(el('div', { class: 'source-panel__label', text: isFaq ? 'Полный текст разъяснения' : 'Полный текст пункта' }));
        var body = el('div', { class: 'source-panel__text' });
        var range = findQuote(full, quote);
        if (range) append(body, [full.slice(0, range[0]), el('mark', { text: full.slice(range[0], range[1]) }), full.slice(range[1])]);
        else body.textContent = full;
        panel.appendChild(body);
      }
      if (!quote && !full) panel.appendChild(el('div', { class: 'source-panel__meta', text: 'Текст источника не передан.' }));
      return panel;
    }

    function statementNode(statement) {
      var node = el('div', { class: 'statement' }, el('p', { class: 'statement__text', text: str(statement.text) }));
      var sources = arr(statement.sources);
      var chips = el('div', { class: 'sources' });
      node.appendChild(chips);
      if (!sources.length) {
        chips.appendChild(el('span', { class: 'sources__none', text: 'источник не указан' }));
        return node;
      }
      sources.forEach(function (source) {
        if (!source || typeof source !== 'object') return;
        var isFaq = source.kind === 'faq';
        var label = str(source.label) || str(source.doc_title) || str(source.key) || 'Источник';
        var id = 'source-' + (++panelSeq);
        var panel = sourcePanel(source, isFaq, id);
        var chip = el('button', {
          type: 'button',
          class: 'source-chip' + (isFaq ? ' source-chip--faq' : ''),
          'aria-expanded': 'false',
          'aria-controls': id,
          title: 'Показать цитату и полный текст',
          onclick: function () {
            var open = panel.hidden;
            panel.hidden = !open;
            chip.setAttribute('aria-expanded', open ? 'true' : 'false');
          }
        });
        var labelNode = el('span');
        if (isFaq && label.toLowerCase().indexOf('разъяснени') < 0) {
          append(labelNode, [el('span', { class: 'source-chip__kind', text: 'Разъяснение службы качества' }), ' · ' + label]);
        } else {
          labelNode.textContent = label;
        }
        chip.appendChild(labelNode);
        chips.appendChild(chip);
        node.appendChild(panel);
      });
      return node;
    }

    function answerBody(result) {
      var nodes = [];
      var statements = arr(result.statements).filter(function (s) { return s && str(s.text).trim(); });
      if (!statements.length) {
        nodes = textBlocks(result.text);
        if (!nodes.length) nodes.push(el('p', { class: 'bubble__text', text: 'Ответ пуст.' }));
      } else {
        var divisions = [];
        statements.forEach(function (s) {
          var d = str(s.division).trim();
          if (d && divisions.indexOf(d) < 0) divisions.push(d);
        });
        if (divisions.length > 1) {
          var common = statements.filter(function (s) { return !str(s.division).trim(); });
          common.forEach(function (s) { nodes.push(statementNode(s)); });
          divisions.forEach(function (d) {
            nodes.push(el('h3', { class: 'division-title', text: d }));
            statements.forEach(function (s) { if (str(s.division).trim() === d) nodes.push(statementNode(s)); });
          });
        } else {
          statements.forEach(function (s) { nodes.push(statementNode(s)); });
        }
      }
      if (str(result.caveat).trim()) {
        nodes.push(el('div', { class: 'note note--caveat' }, [
          el('strong', { class: 'note__title', text: 'Оговорка' }),
          el('div', { class: 'note__body', text: str(result.caveat).trim() })
        ]));
      }
      var seeAlso = arr(result.see_also).map(str).filter(Boolean);
      if (seeAlso.length) nodes.push(el('p', { class: 'see-also', text: 'См. также: ' + seeAlso.join('; ') }));
      return nodes;
    }

    function escalatedBody(result) {
      var ticket = result.ticket && typeof result.ticket === 'object' ? result.ticket : {};
      var nodes = textBlocks(result.text);
      var list = el('dl', { class: 'ticket' });
      var delivery = str(ticket.delivery);
      var demo = delivery === 'demo';
      if (ticket.quality_email) append(list, [el('dt', { text: demo ? 'Служба качества' : 'Кому' }), el('dd', { text: str(ticket.quality_email) })]);
      if (ticket.cc) append(list, [el('dt', { text: demo ? 'Ваша почта' : 'Вы в копии' }), el('dd', { text: str(ticket.cc) + (demo ? ' (демо: письмо не отправлялось)' : '') })]);
      if (ticket.id != null && ticket.id !== '') append(list, [el('dt', { text: 'Обращение' }), el('dd', { text: '№' + str(ticket.id) })]);
      if (list.childNodes.length) nodes.push(list);

      if (delivery.indexOf('error') === 0) {
        nodes.push(el('div', { class: 'note note--danger', text: 'Письмо не удалось отправить, обращение сохранено. ' + delivery.replace(/^error:?\s*/, '') }));
      }
      if (!ticket.cc && (delivery === 'smtp' || delivery === 'http')) {
        nodes.push(el('p', { class: 'bubble__hint', text: 'Чтобы получать копии писем, укажите свою почту вверху страницы.' }));
      }
      if (demo) {
        nodes.push(el('p', { class: 'bubble__hint' }, [
          'Письмо службе качества можно посмотреть и ответить на него в разделе ',
          el('a', { href: 'demo-mail.html', target: '_blank', rel: 'noopener', text: 'Демо-почта' }), '.'
        ]));
      }
      return nodes;
    }

    function metaNode(result) {
      var usage = result.usage && typeof result.usage === 'object' ? result.usage : null;
      var trace = arr(result.trace).filter(function (t) { return t && (t.step || t.detail); });
      if (!usage && !trace.length) return null;
      var meta = el('div', { class: 'row__meta' });
      if (usage) {
        var parts = [];
        if (usage.llm_calls != null) parts.push('Шагов модели: ' + num(usage.llm_calls));
        if (usage.prompt_tokens != null || usage.completion_tokens != null) {
          parts.push('токены: ' + num(usage.prompt_tokens) + ' вход / ' + num(usage.completion_tokens) + ' выход');
        }
        if (rub(usage.cost_rub)) parts.push('≈ ' + rub(usage.cost_rub));
        if (usage.duration_ms != null) parts.push(seconds(usage.duration_ms));
        if (parts.length) meta.appendChild(el('div', { text: parts.join(' · ') }));
      }
      if (trace.length) {
        var list = el('ol', { class: 'trace__list' });
        trace.forEach(function (t) {
          var item = el('li', null, el('span', { class: 'trace__step', text: str(t.step) || 'шаг' }));
          if (str(t.detail)) item.appendChild(document.createTextNode(' — ' + str(t.detail)));
          list.appendChild(item);
        });
        meta.appendChild(el('details', { class: 'trace' }, [el('summary', { text: 'Как агент рассуждал' }), list]));
      }
      return meta.childNodes.length ? meta : null;
    }

    var TAGS = {
      answer: 'Ответ по регламентам',
      clarify: 'Уточняющий вопрос',
      escalated: 'Вопрос передан в службу качества',
      error: 'Ошибка'
    };

    /** Строка чата с ответом агента. live=false — ответ из истории: кнопки действий неактивны. */
    function resultRow(result, live) {
      var kind = ['answer', 'clarify', 'escalated', 'refused', 'error'].indexOf(result.kind) >= 0 ? result.kind : 'answer';
      var bubble = el('article', { class: 'bubble bubble--' + kind });
      if (TAGS[kind]) bubble.appendChild(el('div', { class: 'bubble__tag', text: TAGS[kind] }));

      if (kind === 'answer') {
        append(bubble, answerBody(result));
      } else if (kind === 'escalated') {
        append(bubble, escalatedBody(result));
      } else {
        var blocks = textBlocks(result.text);
        if (!blocks.length && kind === 'error') blocks = [el('p', { class: 'bubble__text', text: 'Не удалось обработать запрос. Попробуйте ещё раз.' })];
        append(bubble, blocks);
      }

      if (kind === 'clarify') {
        var options = arr(result.options).map(str).filter(Boolean);
        if (options.length) {
          var box = el('div', { class: 'bubble__actions', role: 'group', 'aria-label': 'Варианты ответа' });
          options.forEach(function (option) {
            var button = el('button', {
              type: 'button', class: 'btn btn--sm btn--option', text: option, disabled: !live,
              onclick: function () {
                if (state.busy) return;
                button.classList.add('is-chosen');
                send(option);
              }
            });
            box.appendChild(button);
          });
          bubble.appendChild(box);
        }
      }

      if (live && result.can_escalate && (kind === 'answer' || kind === 'clarify')) {
        var note = el('span', { class: 'inline-error', role: 'alert', hidden: true });
        var escalateBtn = el('button', {
          type: 'button', class: 'btn btn--sm', text: 'Спросить службу качества',
          onclick: function () { escalate(escalateBtn, note); }
        });
        bubble.appendChild(el('div', { class: 'bubble__actions bubble__actions--escalate' }, [
          escalateBtn,
          el('span', { class: 'bubble__actions-hint', text: kind === 'clarify'
            ? 'Можно не уточнять — передам вопрос письмом как есть.'
            : 'Если ответ не помог — передам вопрос письмом.' }),
          note
        ]));
      }

      return el('div', { class: 'row row--bot' }, [bubble, metaNode(result)]);
    }

    function errorRow(message, onRetry) {
      var bubble = el('article', { class: 'bubble bubble--error', role: 'alert' }, [
        el('div', { class: 'bubble__tag', text: 'Ошибка' }),
        el('p', { class: 'bubble__text', text: message })
      ]);
      if (onRetry) {
        var row;
        bubble.appendChild(el('div', { class: 'bubble__actions' }, el('button', {
          type: 'button', class: 'btn btn--sm', text: 'Повторить',
          onclick: function () { if (!state.busy) { row.remove(); onRetry(); } }
        })));
        row = el('div', { class: 'row row--bot' }, bubble);
        return row;
      }
      return el('div', { class: 'row row--bot' }, bubble);
    }

    function qualityRow(message) {
      var payload = parsePayload(message.payload);
      var answer = str(message.content).trim() || str(payload.answer).trim();
      var bubble = el('article', { class: 'bubble bubble--quality' }, el('div', { class: 'bubble__tag', text: 'Ответ службы качества' }));
      if (str(payload.question).trim()) bubble.appendChild(el('p', { class: 'quality__question', text: 'На вопрос: ' + str(payload.question).trim() }));
      append(bubble, textBlocks(answer || 'Служба качества ответила на обращение.'));
      if (str(payload.related_label).trim()) {
        bubble.appendChild(el('p', { class: 'quality__related', text: 'Привязано к: ' + str(payload.related_label).trim() }));
      }
      // Текст сообщения уже содержит и пометку о расхождении, и строку о базе знаний — не повторяем их
      return el('div', { class: 'row row--bot' }, bubble);
    }

    // --- отправка вопроса

    function applyResult(result, pending) {
      if (result.conversation_id) setConversation(str(result.conversation_id));
      if (result.message_id != null) state.rendered[result.message_id] = true;
      var row = resultRow(result, true);
      if (pending) pending.replace(row); else addRow(row);
      reveal(row);
    }

    function send(text, isRetry) {
      text = str(text).trim();
      if (!text || state.busy) return;

      retireActions();
      if (!isRetry) addRow(userRow(text));
      var pending = pendingRow();
      addRow(pending.node);
      setBusy(true);
      scrollToBottom();

      var body = { message: text };
      if (state.conversationId) body.conversation_id = state.conversationId;
      if (userEmail()) body.user_email = userEmail();

      var controller = new AbortController();
      state.controller = controller;
      var result = null;
      var badLines = 0;

      function finish() {
        if (state.controller !== controller) return false;   // диалог сброшен, пока шёл запрос
        state.controller = null;
        setBusy(false);
        if (window.matchMedia && window.matchMedia('(pointer: fine)').matches) input.focus();
        return true;
      }

      fetch(API + 'chat', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'Accept': 'application/x-ndjson', 'X-Visitor-Id': visitorId() },
        body: JSON.stringify(body),
        signal: controller.signal
      }).then(function (response) {
        if (!response.ok) return errorFromResponse(response).then(function (err) { throw err; });
        return readNdjson(response, function (event) {
          if (event.type === 'step') pending.setStatus(str(event.text));
          else if (event.type === 'result' || (!event.type && event.kind)) result = event;
          else if (event.type === 'error') result = { kind: 'error', text: str(event.text || event.message || event.detail) };
        }, function () { badLines += 1; });
      }).then(function () {
        if (!finish()) return;
        if (!result) {
          throw new Error(badLines ? 'Сервер вернул ответ в непонятном формате.'
                                   : 'Соединение прервалось раньше, чем пришёл ответ.');
        }
        applyResult(result, pending);
      }).catch(function (err) {
        if (controller.signal.aborted) { pending.remove(); return; }
        finish();
        var row = errorRow(humanError(err), function () { send(text, true); });
        pending.replace(row);
        reveal(row);
      });
    }

    function escalate(button, note) {
      if (state.busy || !state.conversationId) return;
      var body = { conversation_id: state.conversationId };
      if (userEmail()) body.user_email = userEmail();
      var conversation = state.conversationId;
      var label = button.textContent;
      note.hidden = true;
      button.textContent = 'Передаю вопрос…';
      button.disabled = true;
      setBusy(true);
      apiJson(API + 'escalate', { method: 'POST', json: body }).then(function (result) {
        setBusy(false);
        if (conversation !== state.conversationId) return;
        retireActions();
        applyResult(result && typeof result === 'object' ? result : { kind: 'error' }, null);
      }).catch(function (err) {
        setBusy(false);
        button.textContent = label;
        button.disabled = false;
        note.textContent = 'Не получилось передать вопрос. ' + humanError(err);
        note.hidden = false;
      });
    }

    // --- обновления диалога: ответы службы качества

    function byId(a, b) { return (Number(a.id) || 0) - (Number(b.id) || 0); }

    function updatesUrl(after) {
      return API + 'conversations/' + encodeURIComponent(state.conversationId) + '/updates?after=' + encodeURIComponent(after);
    }

    function poll() {
      if (!state.conversationId || state.busy || state.polling) return;
      var conversation = state.conversationId;
      state.polling = true;
      apiJson(updatesUrl(state.cursor)).then(function (data) {
        if (conversation !== state.conversationId) return;
        arr(data && data.messages).slice().sort(byId).forEach(function (message) {
          var id = Number(message.id);
          if (isFinite(id) && id > state.cursor) state.cursor = id;
          if (state.rendered[message.id]) return;
          state.rendered[message.id] = true;
          // Свои вопросы и ответы агента уже на экране — из опроса берём только письма службы качества.
          if (message.kind !== 'quality_reply') return;
          var row = addRow(qualityRow(message));
          reveal(row);
          if (document.hidden) document.title = '● Ответ службы качества — ' + baseTitle;
        });
      }).catch(function () { /* сеть моргнула — попробуем через 5 секунд */ })
        .then(function () { state.polling = false; });
    }

    /** После перезагрузки страницы или возврата из другого раздела восстанавливаем диалог целиком. */
    function restore() {
      if (!state.conversationId) return Promise.resolve();
      var controller = new AbortController();
      var timer = setTimeout(function () { controller.abort(); }, 8000);
      setBusy(true);
      return apiJson(updatesUrl(0), { signal: controller.signal }).then(function (data) {
        var list = arr(data && data.messages).slice().sort(byId);
        list.forEach(function (message, index) {
          var id = Number(message.id);
          if (isFinite(id) && id > state.cursor) state.cursor = id;
          state.rendered[message.id] = true;
          if (message.role === 'user') { addRow(userRow(str(message.content))); return; }
          if (message.kind === 'quality_reply') { addRow(qualityRow(message)); return; }
          var payload = parsePayload(message.payload);
          var result = {};
          Object.keys(payload).forEach(function (k) { result[k] = payload[k]; });
          result.kind = str(message.kind) || str(payload.kind) || 'answer';
          if (!str(result.text)) result.text = str(message.content);
          addRow(resultRow(result, index === list.length - 1));
        });
        if (list.length) {
          scrollToBottom();
          window.requestAnimationFrame(scrollToBottom);
        }
      }).catch(function (err) {
        if (err instanceof HttpError && err.status === 404) setConversation('');
      }).then(function () {
        clearTimeout(timer);
        setBusy(false);
      });
    }

    function newDialog() {
      if (state.controller) { var c = state.controller; state.controller = null; c.abort(); }
      setConversation('');
      state.cursor = 0;
      state.rendered = {};
      clear(messagesEl);
      welcomeEl.hidden = false;
      setBusy(false);
      input.value = '';
      autoGrow();
      window.scrollTo(0, 0);
      input.focus();
    }

    // --- поле ввода

    function autoGrow() {
      // Пустое поле — всегда одна строка (иначе высоту может раздуть перенесённая подсказка).
      if (!input.value) { input.style.height = ''; return; }
      input.style.height = 'auto';
      input.style.height = Math.min(input.scrollHeight, 180) + 'px';
    }

    function submit() {
      var text = input.value.trim();
      if (!text || state.busy) return;
      input.value = '';
      autoGrow();
      send(text);
    }

    form.addEventListener('submit', function (event) { event.preventDefault(); submit(); });
    input.addEventListener('input', autoGrow);
    window.addEventListener('resize', autoGrow);
    input.addEventListener('keydown', function (event) {
      if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
        event.preventDefault();
        submit();
      }
    });
    newBtn.addEventListener('click', newDialog);
    $('#examples').addEventListener('click', function (event) {
      var chip = event.target.closest ? event.target.closest('.example-chip') : null;
      if (chip && !chip.disabled) send(chip.textContent);
    });
    document.addEventListener('visibilitychange', function () {
      if (!document.hidden) { document.title = baseTitle; poll(); }
    });

    // --- база знаний

    function loadInfo() {
      var listEl = $('#kb-list'), emptyEl = $('#kb-empty'), footEl = $('#kb-foot'), summaryEl = $('#kb-summary');
      apiJson(API + 'info').then(function (info) {
        var docs = arr(info && info.documents);
        clear(listEl);
        docs.forEach(function (doc) {
          var meta = [];
          if (doc.division) meta.push(str(doc.division));
          if (doc.clauses != null) meta.push(num(doc.clauses) + ' ' + plural(doc.clauses, ['пункт', 'пункта', 'пунктов']));
          listEl.appendChild(el('li', null, [
            el('span', { text: str(doc.title) || 'Без названия' }),
            meta.length ? el('span', { class: 'kb__meta', text: meta.join(' · ') }) : null
          ]));
        });
        summaryEl.textContent = 'База знаний: ' + docs.length + ' ' + plural(docs.length, ['документ', 'документа', 'документов']);
        emptyEl.hidden = docs.length > 0;
        emptyEl.textContent = 'Регламенты пока не загружены.';
        var foot = [];
        if (info && info.quality_email) foot.push('Служба качества: ' + str(info.quality_email));
        if (info && info.mail_mode === 'demo') foot.push('почта в демо-режиме');
        footEl.textContent = foot.join(' · ');
        footEl.hidden = !foot.length;
        if (info && info.demo_mail === false) { var link = $('#nav-demo-mail'); if (link) link.hidden = true; }
      }).catch(function () {
        emptyEl.hidden = false;
        emptyEl.textContent = 'Не удалось загрузить список документов.';
      });
    }

    // Позицию прокрутки после перезагрузки выставляем сами: диалог восстанавливается с сервера.
    try { window.history.scrollRestoration = 'manual'; } catch (e) { /* не поддерживается */ }

    if ($('#kb-list')) loadInfo();  // блок «База знаний» убран из чата; функция остаётся для встраиваний
    autoGrow();
    restore().then(function () {
      setInterval(poll, POLL_MS);
      poll();
    });
  }

  // ------------------------------------------------------------------ аналитика

  var OUTCOMES = {
    answer: ['Ответ', 'badge--accent'],
    clarify: ['Уточнение', ''],
    escalated: ['В службу качества', 'badge--warn'],
    refused: ['Не по теме', ''],
    error: ['Ошибка', 'badge--danger']
  };

  function badge(text, cls) { return el('span', { class: 'badge' + (cls ? ' ' + cls : ''), text: text }); }

  function ticketBadge(status) {
    if (status === 'answered') return badge('Отвечено', 'badge--ok');
    if (status === 'open') return badge('Ждёт ответа', 'badge--warn');
    return status ? badge(str(status)) : null;
  }

  /** Таблица: columns — [{title, cls, cell(row) -> узел или строка}]. */
  function table(columns, rows) {
    var head = el('tr');
    columns.forEach(function (c) { head.appendChild(el('th', { class: c.cls && c.cls.indexOf('num') >= 0 ? 'num' : null, scope: 'col', text: c.title })); });
    var body = el('tbody');
    rows.forEach(function (row) {
      var tr = el('tr');
      columns.forEach(function (c) { tr.appendChild(el('td', { class: c.cls || null }, c.cell(row))); });
      body.appendChild(tr);
    });
    return el('div', { class: 'table-wrap' }, el('table', null, [el('thead', null, head), body]));
  }

  function fill(container, node, emptyText) {
    clear(container);
    container.appendChild(node || el('p', { class: 'empty', text: emptyText }));
  }

  function bars(rows, labelOf, subOf) {
    var max = rows.reduce(function (m, r) { return Math.max(m, Number(r.count) || 0); }, 0) || 1;
    var list = el('ul', { class: 'bars' });
    rows.forEach(function (row) {
      var fillNode = el('div', { class: 'bar__fill' });
      fillNode.style.width = Math.max(2, Math.round((Number(row.count) || 0) / max * 100)) + '%';
      var sub = subOf ? subOf(row) : '';
      list.appendChild(el('li', null, [
        el('div', { class: 'bar-row__head' }, [
          el('span', { class: 'bar-row__label' }, [labelOf(row), sub ? el('span', { class: 'bar-row__sub', text: sub }) : null]),
          el('span', { class: 'bar-row__count', text: num(row.count) })
        ]),
        el('div', { class: 'bar', 'aria-hidden': 'true' }, fillNode)
      ]));
    });
    return list;
  }

  function tile(label, value, sub, tone) {
    return el('div', { class: 'tile' + (tone ? ' tile--' + tone : '') }, [
      el('span', { class: 'tile__value', text: value }),
      el('span', { class: 'tile__label', text: label }),
      sub ? el('span', { class: 'tile__sub', text: sub }) : null
    ]);
  }

  function initAnalytics() {
    var refreshBtn = $('#refresh-btn');
    var stampEl = $('#updated-at');
    var errorEl = $('#load-error');

    function render(data) {
      var totals = data.totals || {};
      var queries = Number(totals.queries) || 0;
      function share(value) {
        var n = Number(value) || 0;
        return queries ? Math.round(n / queries * 100) + '% запросов' : '';
      }

      var kpi = $('#kpi');
      clear(kpi);
      append(kpi, [
        tile('Запросов', num(totals.queries), Number(totals.error) ? 'из них с ошибкой: ' + num(totals.error) : ''),
        tile('Отвечено по регламентам', num(totals.answer), share(totals.answer), 'accent'),
        tile('Уточнений', num(totals.clarify), share(totals.clarify)),
        tile('Передано в службу качества', num(totals.escalated), share(totals.escalated), 'warn'),
        tile('Не по теме', num(totals.refused), share(totals.refused)),
        tile('Открытых обращений', num(totals.tickets_open), totals.tickets_answered != null ? 'закрыто: ' + num(totals.tickets_answered) : '', Number(totals.tickets_open) ? 'warn' : ''),
        tile('Разъяснений в базе', num(totals.faq), '', 'ok')
      ]);

      var unanswered = arr(data.unanswered);
      fill($('#unanswered'), unanswered.length ? table([
        { title: 'Вопрос', cls: 'wide', cell: function (r) { return str(r.question); } },
        { title: 'Задавали', cls: 'num', cell: function (r) { return num(r.count) + ' ' + plural(r.count, ['раз', 'раза', 'раз']); } },
        { title: 'Последний раз', cls: 'nowrap', cell: function (r) { return fmtDate(r.last_at); } },
        { title: 'Обращение', cell: function (r) { return ticketBadge(r.status); } }
      ], unanswered) : null, 'Пока все вопросы нашли ответ в регламентах.');

      var repeated = arr(data.repeated);
      fill($('#repeated'), repeated.length ? table([
        { title: 'Вопрос', cls: 'wide', cell: function (r) { return str(r.question); } },
        { title: 'Задавали', cls: 'num', cell: function (r) { return num(r.count) + ' ' + plural(r.count, ['раз', 'раза', 'раз']); } }
      ], repeated) : null, 'Повторяющихся вопросов пока нет.');

      var docs = arr(data.top_documents);
      fill($('#top-documents'), docs.length ? bars(docs, function (r) { return str(r.title) || 'Без названия'; }) : null,
        'Данных пока нет: документы появятся здесь после первых ответов.');

      var sections = arr(data.top_sections);
      fill($('#top-sections'), sections.length ? bars(sections,
        function (r) { return str(r.section) || 'Без названия раздела'; },
        function (r) { return str(r.doc_title); }) : null,
        'Данных пока нет: разделы появятся здесь после первых ответов.');

      var cost = data.cost || {};
      var costEl = $('#cost');
      clear(costEl);
      var requests = Number(cost.requests) || 0;
      if (!requests) {
        costEl.appendChild(el('p', { class: 'empty', text: 'Запросов к модели пока не было.' }));
      } else {
        costEl.appendChild(el('div', { class: 'kpi-grid kpi-grid--sm' }, [
          tile('Обращений к модели на запрос', num(cost.avg_llm_calls), 'в среднем'),
          tile('Токенов на входе', num(Math.round(Number(cost.avg_prompt_tokens) || 0)), 'в среднем на запрос'),
          tile('Токенов на выходе', num(Math.round(Number(cost.avg_completion_tokens) || 0)), 'в среднем на запрос'),
          tile('Стоимость запроса', rub(cost.avg_cost_rub) ? '≈ ' + rub(cost.avg_cost_rub) : '—', rub(cost.avg_cost_rub) ? 'в среднем' : 'цена модели не задана'),
          tile('Время ответа', seconds(cost.avg_duration_ms) || '—', 'в среднем'),
          tile('Запросов учтено', num(cost.requests))
        ]));
        var steps = arr(cost.by_step);
        if (steps.length) {
          costEl.appendChild(table([
            { title: 'Шаг агента', cell: function (r) { return str(r.step); } },
            { title: 'Вызовов модели', cls: 'num', cell: function (r) { return num(r.calls); } },
            { title: 'Токены на входе', cls: 'num', cell: function (r) { return num(r.prompt_tokens); } },
            { title: 'Токены на выходе', cls: 'num', cell: function (r) { return num(r.completion_tokens); } }
          ], steps));
        }
      }

      var recent = arr(data.recent);
      fill($('#recent'), recent.length ? table([
        { title: 'Когда', cls: 'nowrap', cell: function (r) { return fmtDate(r.created_at); } },
        { title: 'Вопрос', cls: 'wide', cell: function (r) { return str(r.question); } },
        { title: 'Результат', cell: function (r) { var o = OUTCOMES[r.outcome]; return o ? badge(o[0], o[1]) : (r.outcome ? badge(str(r.outcome)) : '—'); } },
        { title: 'Подразделение', cell: function (r) { return str(r.division) || '—'; } },
        { title: 'Шагов', cls: 'num', cell: function (r) { return r.steps != null ? num(r.steps) : '—'; } },
        { title: 'Время', cls: 'num', cell: function (r) { return r.duration_ms != null ? seconds(r.duration_ms) : '—'; } }
      ], recent) : null, 'Запросов пока не было. Задайте вопрос в чате — он появится здесь.');
    }

    function load() {
      refreshBtn.disabled = true;
      stampEl.textContent = 'Обновляю…';
      apiJson(API + 'analytics').then(function (data) {
        render(data && typeof data === 'object' ? data : {});
        errorEl.hidden = true;
        stampEl.textContent = 'Обновлено в ' + new Date().toLocaleTimeString('ru-RU');
      }).catch(function (err) {
        errorEl.textContent = 'Не удалось загрузить аналитику. ' + humanError(err);
        errorEl.hidden = false;
        stampEl.textContent = '';
      }).then(function () { refreshBtn.disabled = false; });
    }

    refreshBtn.addEventListener('click', load);
    load();
  }

  // ------------------------------------------------------------------ демо-почта

  var ORPHANS = 'orphans';

  var REPLY_OUTCOMES = {
    learned: ['ok', 'Ответ принят и добавлен в базу знаний. Сотрудник увидит его в чате, а на такой же вопрос бот теперь ответит сам.'],
    interim: ['warn', 'Письмо сохранено как промежуточное, обращение остаётся открытым. Когда будет окончательный ответ — отправьте его сюда же.'],
    ignored: ['warn', 'Письмо не учтено: оно не распознано как ответ службы качества (например, автоответ или отправитель не из списка адресов службы качества). Обращение остаётся открытым.'],
    unmatched: ['danger', 'Письмо не удалось привязать к обращению, поэтому ответ не сохранён. Обновите страницу и проверьте, что обращение ещё существует.']
  };

  var EMAIL_OUTCOMES = {
    learned: ['Добавлено в базу знаний', 'badge--ok'],
    interim: ['Промежуточный ответ', 'badge--warn'],
    ignored: ['Не учтено', ''],
    unmatched: ['Не привязано к обращению', 'badge--danger']
  };

  function initDemoMail() {
    var layoutEl = $('#mail');
    var disabledEl = $('#mail-disabled');
    var errorEl = $('#load-error');
    var listEl = $('#thread-list');
    var listEmptyEl = $('#thread-list-empty');
    var headEl = $('#thread-head');
    var emailsEl = $('#thread-emails');
    var replyForm = $('#reply-form');
    var replyBody = $('#reply-body');
    var replyBtn = $('#reply-btn');
    var closedEl = $('#thread-closed');
    var outcomeEl = $('#reply-outcome');
    var boxEl = $('#quality-box');

    var state = { raw: '', tickets: [], emails: [], selected: '', drafts: {}, sending: false, loading: false };

    function emailsOf(key) {
      return state.emails.filter(function (e) {
        return key === ORPHANS ? (e.ticket_id == null || !ticketById(e.ticket_id)) : String(e.ticket_id) === key;
      }).sort(function (a, b) { return (Number(a.id) || 0) - (Number(b.id) || 0); });
    }

    function ticketById(id) {
      for (var i = 0; i < state.tickets.length; i += 1) if (String(state.tickets[i].id) === String(id)) return state.tickets[i];
      return null;
    }

    function threadKeys() {
      var keys = state.tickets.map(function (t) { return String(t.id); });
      if (emailsOf(ORPHANS).length) keys.push(ORPHANS);
      return keys;
    }

    function select(key) {
      if (key === state.selected) return;
      state.drafts[state.selected] = replyBody.value;
      state.selected = key;
      replyBody.value = state.drafts[key] || '';
      outcomeEl.hidden = true;
      renderList();
      renderThread();
    }

    function renderList() {
      var focusedKey = document.activeElement && listEl.contains(document.activeElement) ? document.activeElement.dataset.key : '';
      clear(listEl);
      threadKeys().forEach(function (key) {
        var ticket = key === ORPHANS ? null : ticketById(key);
        var count = emailsOf(key).length;
        var button = el('button', {
          type: 'button', class: 'thread-item', dataset: { key: key },
          'aria-current': key === state.selected ? 'true' : null,
          onclick: function () { select(key); }
        }, ticket ? [
          el('span', { class: 'thread-item__top' }, [el('span', { text: 'Обращение №' + str(ticket.id) }), ticketBadge(ticket.status)]),
          el('span', { class: 'thread-item__q', text: str(ticket.question) || 'Без текста вопроса' }),
          el('span', { class: 'thread-item__meta', text: fmtDate(ticket.created_at) + ' · ' + count + ' ' + plural(count, ['письмо', 'письма', 'писем']) })
        ] : [
          el('span', { class: 'thread-item__top' }, el('span', { text: 'Без обращения' })),
          el('span', { class: 'thread-item__q', text: 'Письма, которые не удалось привязать к обращению' }),
          el('span', { class: 'thread-item__meta', text: count + ' ' + plural(count, ['письмо', 'письма', 'писем']) })
        ]);
        listEl.appendChild(el('li', null, button));
        if (key === focusedKey) button.focus();
      });
      listEmptyEl.hidden = listEl.childNodes.length > 0;
      if (!listEl.childNodes.length) listEmptyEl.textContent = 'Обращений пока нет.';
    }

    function emailNode(email) {
      var incoming = email.direction === 'in';
      var fields = el('dl', { class: 'email__fields' });
      function field(name, value, cls) {
        if (!str(value).trim()) return;
        append(fields, [el('dt', { text: name }), el('dd', { class: cls || null, text: str(value) })]);
      }
      field('От', email.from_addr);
      field('Кому', email.to_addr);
      field('Копия', email.cc_addr);
      field('Тема', email.subject, 'email__subject');

      var foot = [];
      var delivery = str(email.delivery);
      if (delivery.indexOf('error') === 0) foot.push(badge('Ошибка отправки: ' + delivery.replace(/^error:?\s*/, ''), 'badge--danger'));
      else if (delivery === 'demo') foot.push(badge(incoming ? 'Написано в демо-почте' : 'Демо: письмо не уходило наружу'));
      else if (delivery === 'smtp') foot.push(badge('Отправлено по SMTP'));
      else if (delivery === 'http') foot.push(badge('Отправлено через почтовый сервис'));
      else if (delivery === 'imap') foot.push(badge('Получено по IMAP'));
      var outcome = EMAIL_OUTCOMES[email.outcome];
      if (incoming && outcome) foot.push(badge(outcome[0], outcome[1]));

      return el('article', { class: 'email ' + (incoming ? 'email--in' : 'email--out') }, [
        el('div', { class: 'email__bar' }, [
          el('span', { class: 'email__dir', text: incoming ? 'Ответ службы качества' : 'Письмо от бота' }),
          el('span', { text: fmtDate(email.created_at) })
        ]),
        fields,
        el('div', { class: 'email__body', text: str(email.body) }),
        foot.length ? el('div', { class: 'email__foot' }, foot) : null
      ]);
    }

    function renderThread() {
      var key = state.selected;
      var ticket = key && key !== ORPHANS ? ticketById(key) : null;
      clear(headEl);
      clear(emailsEl);
      if (!key) {
        headEl.appendChild(el('p', { class: 'empty', text: 'Писем пока нет. Задайте в чате вопрос, на который в регламентах нет ответа, — бот напишет в службу качества, и письмо появится здесь.' }));
        replyForm.hidden = true;
        closedEl.hidden = true;
        return;
      }
      if (ticket) {
        headEl.appendChild(el('h2', { text: str(ticket.question) || 'Обращение №' + str(ticket.id) }));
        var meta = el('div', { class: 'thread__meta' }, [ticketBadge(ticket.status), el('span', { text: 'Обращение №' + str(ticket.id) })]);
        if (ticket.user_email) meta.appendChild(el('span', { text: 'сотрудник: ' + str(ticket.user_email) }));
        if (ticket.created_at) meta.appendChild(el('span', { text: 'создано ' + fmtDate(ticket.created_at) }));
        if (ticket.answered_at) meta.appendChild(el('span', { text: 'отвечено ' + fmtDate(ticket.answered_at) }));
        headEl.appendChild(meta);
        if (ticket.status !== 'answered' && ticket.mine === false) {
          headEl.appendChild(el('p', { class: 'empty', text: 'Это обращение создано в другом браузере, поэтому ответить на него здесь нельзя. '
            + 'Задайте вопрос в чате этого браузера — ваше обращение появится в списке, и на него можно будет ответить.' }));
        }
      } else {
        headEl.appendChild(el('h2', { text: 'Письма без обращения' }));
      }
      var emails = emailsOf(key);
      emails.forEach(function (email) { emailsEl.appendChild(emailNode(email)); });
      if (!emails.length) emailsEl.appendChild(el('p', { class: 'empty', text: 'В этой переписке пока нет писем.' }));

      var open = !!ticket && ticket.status !== 'answered' && ticket.mine !== false;
      replyForm.hidden = !open;
      // Сразу после отправки ответа показываем итог отправки, а не дублирующую его пометку «закрыто».
      closedEl.hidden = !(ticket && ticket.status === 'answered') || !outcomeEl.hidden;
    }

    function apply(data) {
      state.tickets = arr(data.tickets).slice().sort(function (a, b) { return (Number(b.id) || 0) - (Number(a.id) || 0); });
      state.emails = arr(data.emails);
      var keys = threadKeys();
      if (keys.indexOf(state.selected) < 0) {
        var firstOpen = state.tickets.filter(function (t) { return t.status !== 'answered' && t.mine !== false; })[0];
        var next = firstOpen ? String(firstOpen.id) : (keys[0] || '');
        state.drafts[state.selected] = replyBody.value;
        state.selected = next;
        replyBody.value = state.drafts[next] || '';
      }
      boxEl.textContent = data.quality_email ? 'Ящик службы качества: ' + str(data.quality_email) : '';
      renderList();
      renderThread();
    }

    function showDisabled(text) {
      layoutEl.hidden = true;
      disabledEl.hidden = false;
      if (text) $('#mail-disabled-text').textContent = text;
    }

    function load() {
      if (state.loading) return Promise.resolve();
      state.loading = true;
      return apiJson(API + 'demo-mail').then(function (data) {
        data = data && typeof data === 'object' ? data : {};
        errorEl.hidden = true;
        if (data.enabled === false) { showDisabled(''); return; }
        layoutEl.hidden = false;
        disabledEl.hidden = true;
        var raw = JSON.stringify(data);
        if (raw === state.raw) return;          // ничего не изменилось — не трогаем страницу
        state.raw = raw;
        apply(data);
      }).catch(function (err) {
        if (err instanceof HttpError && (err.status === 403 || err.status === 404)) { showDisabled(''); return; }
        errorEl.textContent = 'Не удалось загрузить почту. ' + humanError(err);
        errorEl.hidden = false;
      }).then(function () { state.loading = false; });
    }

    function showOutcome(tone, text) {
      outcomeEl.className = 'outcome outcome--' + tone;
      outcomeEl.textContent = text;
      outcomeEl.hidden = false;
    }

    replyForm.addEventListener('submit', function (event) {
      event.preventDefault();
      var body = replyBody.value.trim();
      var key = state.selected;
      var ticket = ticketById(key);
      if (state.sending || !ticket) return;
      if (!body) { showOutcome('warn', 'Напишите текст ответа.'); replyBody.focus(); return; }
      state.sending = true;
      replyBtn.disabled = true;
      replyBtn.textContent = 'Отправляю…';
      apiJson(API + 'demo-mail/reply', { method: 'POST', json: { ticket_id: ticket.id, body: body } }).then(function (res) {
        var outcome = str(res && res.outcome);
        var known = REPLY_OUTCOMES[outcome];
        if (outcome === 'learned' || outcome === 'interim') {
          state.drafts[key] = '';
          if (state.selected === key) replyBody.value = '';
        }
        if (state.selected === key) {
          if (known) showOutcome(known[0], known[1]);
          else showOutcome('warn', 'Письмо отправлено. Результат обработки: ' + (outcome || 'неизвестен') + '.');
        }
      }).catch(function (err) {
        if (state.selected === key) showOutcome('danger', 'Не удалось отправить ответ. ' + humanError(err));
      }).then(function () {
        state.sending = false;
        replyBtn.disabled = false;
        replyBtn.textContent = 'Ответить всем';
        return load();
      });
    });

    load();
    setInterval(function () { if (!document.hidden) load(); }, POLL_MS);
    document.addEventListener('visibilitychange', function () { if (!document.hidden) load(); });
  }

  // ------------------------------------------------------------------ запуск

  function start() {
    var page = document.body.getAttribute('data-page');
    if (page === 'chat') initChat();
    else if (page === 'analytics') initAnalytics();
    else if (page === 'demo-mail') initDemoMail();
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
  else start();
})();
