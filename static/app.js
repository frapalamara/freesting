/* JavaScript del 2009: deve girare sul browser di una TV del 2011.
   Senza script i tasti funzionano lo stesso, ricaricando la pagina. */
(function () {
  function $(id) { return document.getElementById(id); }

  function chiedi(metodo, url, corpo, fatto) {
    var x = new XMLHttpRequest();
    x.onreadystatechange = function () {
      if (x.readyState == 4) fatto(x.status == 200 ? x.responseText : null);
    };
    x.open(metodo, url, true);
    if (corpo) x.setRequestHeader('Content-Type', 'application/x-www-form-urlencoded');
    x.send(corpo);
  }

  function testo(id, valore) {
    var n = $(id);
    if (n.innerHTML != valore) n.innerHTML = valore;
  }

  // Le liste si riscrivono solo se cambiano: altrimenti si perde la selezione del telecomando.
  var viste = {};
  function lista(id, html) {
    if (viste[id] !== html) { viste[id] = html; $(id).innerHTML = html; }
  }

  function mostra(risposta) {
    if (!risposta || !$('telecomando')) return;
    var s = JSON.parse(risposta);
    testo('titolo', s.titolo);
    testo('stato-tv', s.stato);
    testo('tempo', s.tempo);
    testo('dopo', s.dopo);
    $('avanzamento').style.width = s.percento + '%';
    $('telecomando').className = 'telecomando' + (s.errore ? ' guasto' : '');
    $('centrale').value = s.suona ? 'pausa' : 'riprendi';
    $('centrale').title = s.suona ? 'Pausa' : 'Riproduci';
    $('segno-centrale').className = 'segno ' + (s.suona ? 'pausa' : 'play');
    testo('nome-centrale', s.suona ? 'Pausa' : 'Riproduci');
    $('piano-b').style.display = s.vid ? 'block' : 'none';
    testo('continua-si', s.continua ? 'sì' : 'no');
    $('continua').className = 'tasto subito' + (s.continua ? ' acceso' : '');
    testo('preferito-si', s.preferito ? 'Nei preferiti' : 'Salva nei preferiti');
    $('preferito').className = 'tasto segna subito' + (s.preferito ? ' segnato' : '');
    $('piano-b').vid.value = s.vid;
    lista('coda', s.coda);
    lista('simili', s.simili);
  }

  function aggiorna() { chiedi('GET', '/tv/stato?' + new Date().getTime(), null, mostra); }

  document.onclick = function (evento) {
    var n = (evento || window.event).target;
    while (n && n.nodeName != 'BUTTON') n = n.parentNode;
    if (!n || !n.form || !/\bsubito\b/.test(n.className)) return true;
    var corpo = 'xhr=1&azione=' + encodeURIComponent(n.value);
    if (n.form.vid) corpo += '&vid=' + encodeURIComponent(n.form.vid.value);
    chiedi('POST', '/tv', corpo, function (risposta) {
      if (risposta && n.value == 'coda') { n.innerHTML = 'In coda'; n.className = 'tasto fatto'; }
      if (risposta && n.value == 'preferito' && n.id != 'preferito')
        n.className = 'tasto segna subito' + (/segnato/.test(n.className) ? '' : ' segnato');
      mostra(risposta);
    });
    return false;
  };

  if ($('telecomando')) { aggiorna(); setInterval(aggiorna, 2500); }
  if ($('stato')) setInterval(function () {
    chiedi('GET', '/stato?' + new Date().getTime(), null, function (r) { if (r) $('stato').innerHTML = r; });
  }, 15000);
})();
