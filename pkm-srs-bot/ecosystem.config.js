module.exports = {
  apps: [{
    name: "pkm-srs",
    script: "launcher.py",
    interpreter: "C:\\Python314\\python.exe",
    cwd: "C:\\Users\\Asus\\Downloads\\AI Memory Assistant\\pkm-srs-bot",
    env: {
      PYTHONPATH: "C:\\Users\\Asus\\AppData\\Roaming\\Python\\Python314\\site-packages;C:\\Users\\Asus\\Downloads\\AI Memory Assistant\\pkm-srs-bot",
      PYTHONNOUSERSITE: ""
    },
    max_restarts: 10,
    restart_delay: 5000
  }]
};
