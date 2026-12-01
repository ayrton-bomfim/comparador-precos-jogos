function SelosPlataforma({ plataformas }) {
  return (
    <span className="console-plataformas">
      {['PS5', 'PS4'].filter((p) => plataformas?.includes(p)).map((plataforma) => (
        <span key={plataforma} className={`console-selo-plataforma console-selo-${plataforma.toLowerCase()}`}>
          {plataforma}
        </span>
      ))}
    </span>
  )
}

export default SelosPlataforma
