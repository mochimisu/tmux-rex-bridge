{
  stdenvNoCC,
  fetchurl,
  undmg,
}:
stdenvNoCC.mkDerivation {
  pname = "rex-app";
  version = "1.0.0-2275";
  src = fetchurl {
    url = "https://blob.superlogical.com/public/rex-app/stable/Rex-1.0.0-2275.dmg";
    hash = "sha256-bDkZ7sG1zKglqY/LvMSTadlmOuCRzz7IHbShTUCkbb0=";
  };
  nativeBuildInputs = [undmg];
  sourceRoot = ".";
  dontFixup = true;
  installPhase = ''
    mkdir -p "$out/Applications"
    cp -R Rex.app "$out/Applications/"
  '';
}
