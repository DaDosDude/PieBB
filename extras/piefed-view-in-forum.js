/* "View in forum" in PieFed's post and comment option menus, pointing at PieBB.
   Paste into PieFed's Admin -> Misc (/admin/misc) -> Additional JS. AGPL-3.0, same as PieFed. */
(function () {
  var FORUM = "https://forum.example.com";   // your PieBB address, no trailing slash
  var LABEL = "View in forum";

  function item(href) {
    var li = document.createElement("li");
    li.className = "piebb-view";
    var a = document.createElement("a");
    a.className = "dropdown-item no-underline";
    a.rel = "nofollow noindex";
    a.href = href;
    a.style.whiteSpace = "normal";
    var icon = document.createElement("span");
    icon.className = "fe fe-external-link";
    a.appendChild(icon);
    a.appendChild(document.createTextNode(" " + LABEL));
    li.appendChild(a);
    return li;
  }

  function add(menu) {
    // the menu fills itself over htmx when it scrolls into view; skip it until it has
    if (!menu || menu.querySelector(".piebb-view") || !menu.querySelector("li, a")) return;
    var by = menu.getAttribute("aria-labelledby") || "";
    var m = by.match(/^(post|comment)_options_link_(\d+)$/);
    if (!m) return;
    menu.appendChild(item(FORUM + (m[1] === "post" ? "/p/" : "/comment/") + m[2]));
  }

  function scan(root) {
    (root || document).querySelectorAll(
      'ul[aria-labelledby^="post_options_link_"], ul[aria-labelledby^="comment_options_link_"]'
    ).forEach(add);
  }

  // menus are swapped in by htmx one at a time, and PieFed renders them on scroll
  document.body.addEventListener("htmx:afterSettle", function () { scan(); });
  document.addEventListener("shown.bs.dropdown", function () { scan(); });
  scan();

  // low-bandwidth mode opens the options as their own page instead of a menu
  var lb = location.pathname.match(/^\/post\/(\d+)(?:\/comment\/(\d+))?(?:\/[^/]+)?\/options_menu$/);
  if (lb) {
    var list = document.querySelector("ul, .list-group, main");
    if (list) list.appendChild(item(FORUM + (lb[2] ? "/comment/" + lb[2] : "/p/" + lb[1])));
  }
})();
